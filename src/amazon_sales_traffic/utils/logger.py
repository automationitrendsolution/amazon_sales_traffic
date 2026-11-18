"""Logging: a dated log file always, plus a console that adapts to where it is running.

* Interactive terminal: an animated live panel at the bottom of the screen - one spinner line
  per SP-API region with a progress bar, the marketplace/day/step it is on and running counts -
  while log lines scroll above it. Everything is drawn by one thread under one lock, so the
  parallel region workers can never interleave half-lines.
* Cron / pipe / `TERM=dumb` / `AST_NO_ANIMATION=1`: no escape codes at all. Plain timestamped
  lines; the console shows WARNING and above (INFO with --verbose) and the dated file in
  logs/ gets everything.

Every handler carries a redaction filter, so a secret that ends up in an exception message is
logged as *** and never reaches a terminal or a file.
"""

from __future__ import annotations

import atexit
import datetime as dt
import logging
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config.settings import redact
from . import console_ui as ui

LOGGER_NAME = "amazon_sales_traffic"
FILE_FORMAT = "%(asctime)s %(levelname)-7s amazon_sales_traffic [%(process)d] %(threadName)s: %(message)s"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def get_logger(name: str = "") -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{name}" if name else LOGGER_NAME)


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = redact(message, self.secrets)
        if clean != message:
            record.msg, record.args = clean, None
        if record.exc_info:
            # Render the traceback now, redacted, and drop the raw exception.
            text = logging.Formatter().formatException(record.exc_info)
            record.msg = f"{record.getMessage()}\n{redact(text, self.secrets)}"
            record.args, record.exc_info, record.exc_text = None, None, None
        return True


# ── live console ─────────────────────────────────────────────────────────────
@dataclass
class Lane:
    """One region worker's progress, as drawn on the live panel.

    `markets` holds per-marketplace progress: code -> [done, total, state]."""
    name: str
    total: int = 0
    done: int = 0
    failed: int = 0
    rows: int = 0
    step: str = "starting"
    target: str = ""
    state: str = "running"          # running | ok | failed | skipped
    started: float = field(default_factory=time.monotonic)
    markets: dict = field(default_factory=dict)
    current: str = ""

    def add_market(self, code: str, total: int) -> None:
        entry = self.markets.setdefault(code, [0, 0, "pending"])
        entry[1] += total

    def update(self, step: str | None = None, target: str | None = None,
               market: str | None = None) -> None:
        if step is not None:
            self.step = step
        if target is not None:
            self.target = target
            market = market or (target.split()[0] if target else None)
        if market:
            self.current = market
            if market in self.markets and self.markets[market][2] == "pending":
                self.markets[market][2] = "active"

    def advance(self, rows: int = 0, ok: bool = True, market: str | None = None) -> None:
        self.done += 1
        self.rows += rows
        if not ok:
            self.failed += 1
        entry = self.markets.get(market or self.current)
        if entry:
            entry[0] += 1
            if not ok:
                entry[2] = "failed"
            elif entry[0] >= entry[1] and entry[2] != "failed":
                entry[2] = "ok"

    def finish(self, state: str = "ok", step: str = "finished") -> None:
        self.state, self.step, self.target = state, step, ""
        for entry in self.markets.values():
            if entry[2] in ("pending", "active"):
                entry[2] = "ok" if state == "ok" and entry[0] >= entry[1] else "stopped"

    def eta(self) -> float | None:
        if not self.done or self.done >= self.total or self.state != "running":
            return None
        per_item = (time.monotonic() - self.started) / self.done
        return per_item * (self.total - self.done)


class LiveConsole:
    """Animated status panel pinned below scrolling log lines (interactive terminals only)."""

    FPS = 12

    def __init__(self, title: str, stream=None, colour: bool = True) -> None:
        self.title = title
        self.stream = stream or sys.stderr
        self.style = ui.Style(colour)
        self.lanes: dict[str, Lane] = {}
        self.enabled = True
        self._lock = threading.RLock()
        self._drawn = 0
        self._frame = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = time.monotonic()

    # public API -----------------------------------------------------------
    def start(self) -> "LiveConsole":
        self.stream.write("\x1b[?25l")           # hide the cursor while animating
        self.stream.flush()
        atexit.register(self.stop)
        self._thread = threading.Thread(target=self._loop, name="console", daemon=True)
        self._thread.start()
        return self

    def lane(self, name: str, total: int = 0) -> Lane:
        with self._lock:
            lane = Lane(name=name, total=total)
            self.lanes[name] = lane
            return lane

    def write_line(self, line: str) -> None:
        """Print a log line (or a whole block) above the panel."""
        with self._lock:
            if self._stop.is_set():               # panel finished: plain output from here on
                self.stream.write(line + "\n")
                self.stream.flush()
                return
            self._clear()
            self.stream.write(line + "\n")
            self._draw()
            self.stream.flush()

    def block(self, text: str) -> None:
        """A card or table: printed above the panel while running, plainly after stop()."""
        self.write_line(text)

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        with self._lock:
            self._clear()
            self._draw(final=True)
            self._drawn = 0                       # leave the final panel on screen
            self.stream.write("\x1b[?25h")
            self.stream.flush()

    # drawing --------------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.wait(1 / self.FPS):
            with self._lock:
                self._frame += 1
                self._clear()
                self._draw()
                self.stream.flush()

    def _clear(self) -> None:
        if self._drawn:
            self.stream.write(f"\x1b[{self._drawn}F\x1b[J")   # up N lines, clear to end
            self._drawn = 0

    @staticmethod
    def _fit(text: str, width: int) -> str:
        """Truncate to the terminal width (a wrapped line would break the cursor arithmetic)."""
        if ui.visible_len(text) <= width:
            return text
        return _ANSI_RE.sub("", text)[: max(0, width - 1)] + "…"

    def _draw(self, final: bool = False) -> None:
        if not self.lanes and not final:
            return
        s = self.style
        width = max(50, shutil.get_terminal_size((100, 20)).columns) - 1
        elapsed = _clock(time.monotonic() - self._t0)
        head = f"─ {s(self.title, ui.BOLD, ui.ACCENT)} "
        tail = f" {s(elapsed, ui.DIM)} ─"
        lines = [s("╭", ui.DIM) + head
                 + s("─" * max(0, width - 1 - ui.visible_len(head) - ui.visible_len(tail)),
                     ui.DIM) + tail]
        done = total = rows = failed = 0
        for lane in self.lanes.values():
            done, total = done + lane.done, total + lane.total
            rows, failed = rows + lane.rows, failed + lane.failed
            lines.append(self._fit(s("│ ", ui.DIM) + self._lane_line(lane), width))
            chips = self._chips(lane)
            if chips:
                lines.append(self._fit(s("│ ", ui.DIM) + "       " + chips, width))
        pct = f"{100 * done / total:.0f}%" if total else "–"
        summary = (f"{s(pct, ui.BOLD)}  {done}/{total} reports  ·  {rows:,} rows saved"
                   + (f"  ·  {s(f'{failed} failed', ui.BAD)}" if failed else ""))
        lines.append(s("╰─ ", ui.DIM) + summary)
        self.stream.write("\n".join(lines) + "\n")
        self._drawn = len(lines)

    def _chips(self, lane: Lane) -> str:
        s = self.style
        colours = {"ok": ui.OK, "failed": ui.BAD, "active": ui.ACCENT, "pending": ui.MUTED,
                   "stopped": ui.WARN}
        marks = {"ok": "✓", "failed": "✗", "pending": "○", "stopped": "■"}
        out = []
        for code, (d, t, state) in lane.markets.items():
            mark = _SPINNER[self._frame % len(_SPINNER)] if state == "active" else marks[state]
            out.append(s(f"{mark} {code} {d}/{t}", colours[state]))
        return "   ".join(out)

    def _lane_line(self, lane: Lane) -> str:
        s = self.style
        if lane.state == "running":
            icon = s(_SPINNER[self._frame % len(_SPINNER)], ui.ACCENT, ui.BOLD)
        elif lane.state == "ok":
            icon = s("✓", ui.OK, ui.BOLD)
        elif lane.state == "skipped":
            icon = s("–", ui.DIM)
        else:
            icon = s("✗", ui.BAD, ui.BOLD)
        frac = (lane.done / lane.total) if lane.total else (1.0 if lane.state != "running" else 0)
        bar = ui.smooth_bar(frac, 22, s, ui.BAD if lane.failed else ui.OK)
        count = s(f"{lane.done:>3}/{lane.total:<3}", ui.BOLD)
        detail = f"{s(lane.target, ui.BOLD)} {s('·', ui.DIM)} {lane.step}" if lane.target \
            else s(lane.step, ui.MUTED)
        eta = lane.eta()
        timing = _clock(time.monotonic() - lane.started) + (f"  eta {_clock(eta)}" if eta else "")
        return (f"{icon} {s(lane.name.ljust(3), ui.BOLD)}  {bar} {count} "
                f"{s(f'{lane.rows:>9,} rows', ui.MUTED)}  {s(timing, ui.DIM)}  {detail}")


def _clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600:d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class NullConsole:
    """Same API as LiveConsole for cron/pipes: progress is tracked but nothing is drawn."""

    enabled = False

    def lane(self, name: str, total: int = 0) -> Lane:
        return Lane(name=name, total=total)

    def stop(self) -> None:
        pass

    def write_line(self, line: str) -> None:
        sys.stderr.write(line + "\n")

    def block(self, text: str) -> None:
        """Cards/tables are a terminal nicety: under cron the log lines already say it all."""


class _LiveHandler(logging.Handler):
    """Routes console log records through the live panel so they print above it."""

    def __init__(self, console: LiveConsole) -> None:
        super().__init__()
        self.console = console
        s = console.style
        self.colours = {"DEBUG": (ui.DIM,), "INFO": (ui.ACCENT,), "WARNING": (ui.WARN, ui.BOLD),
                        "ERROR": (ui.BAD, ui.BOLD), "CRITICAL": (ui.BAD, ui.BOLD)}
        self._s = s

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "file_only", False):   # shown on screen as a table instead
            return
        try:
            stamp = dt.datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
            level = self._s(f"{record.levelname:<7}", *self.colours.get(record.levelname, ()))
            lane = record.threadName if record.threadName not in ("MainThread",) else ""
            where = self._s(f"[{lane}] ", "2") if lane else ""
            message = record.getMessage()
            if record.levelno >= logging.WARNING:
                message = self._s(message, *self.colours[record.levelname][:1])
            self.console.write_line(f"{self._s(stamp, '2')} {level} {where}{message}")
        except Exception:  # noqa: BLE001 - logging must never crash the job
            self.handleError(record)


def interactive() -> bool:
    return (sys.stderr.isatty() and os.environ.get("TERM", "") != "dumb"
            and not os.environ.get("AST_NO_ANIMATION"))


def setup_logging(level: str, log_dir: Path, secrets: tuple[str, ...], verbose: bool = False,
                  title: str = "Amazon Sales & Traffic", animate: bool = True,
                  retention_days: int = 30, quiet_when_piped: bool = True):
    """Configure handlers; returns the console (LiveConsole or NullConsole)."""
    root = get_logger()
    root.handlers.clear()
    root.setLevel(logging.DEBUG)
    root.propagate = False
    redactor = RedactingFilter(secrets)

    log_dir.mkdir(parents=True, exist_ok=True)
    _prune(log_dir, retention_days)
    file_handler = logging.FileHandler(
        log_dir / f"amazon_sales_traffic_{dt.date.today():%Y%m%d}.log", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG if verbose else getattr(logging, level))
    file_handler.setFormatter(logging.Formatter(FILE_FORMAT))
    file_handler.addFilter(redactor)
    root.addHandler(file_handler)

    console_level = logging.DEBUG if verbose else getattr(logging, level)
    if animate and interactive():
        colour = os.environ.get("NO_COLOR") is None
        console = LiveConsole(title, colour=colour).start()
        handler: logging.Handler = _LiveHandler(console)
    else:
        console = NullConsole()
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(FILE_FORMAT))
        if quiet_when_piped and not sys.stderr.isatty() and not verbose:
            # Under cron the dated file already has everything; cron.log gets only problems.
            console_level = max(console_level, logging.WARNING)
    handler.setLevel(console_level)
    handler.addFilter(redactor)
    root.addHandler(handler)
    return console


def _prune(log_dir: Path, days: int) -> None:
    cutoff = time.time() - days * 86400
    for path in log_dir.glob("amazon_sales_traffic_*.log"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass

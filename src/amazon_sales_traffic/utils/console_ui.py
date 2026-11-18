"""Terminal presentation: colours, framed cards and tables.

Only ever used when stderr/stdout is an interactive terminal; under cron or a pipe the callers
fall back to plain log lines, so log files never contain escape codes or box characters.
`NO_COLOR` (https://no-color.org) turns colour off while keeping the layout.
"""

from __future__ import annotations

import os
import re
import shutil
import sys

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# One palette for the whole tool.
ACCENT, OK, WARN, BAD, DIM, BOLD, MUTED = "38;5;39", "38;5;42", "38;5;214", "38;5;203", "2", "1", \
    "38;5;245"

STATUS_COLOURS = {
    "SUCCESS": OK, "LOADED": OK, "ready": OK, "HEALTHY": OK, "ok": OK,
    "INCOMPLETE": ACCENT, "DRY_RUN": ACCENT, "unverified": WARN, "RUNNING": ACCENT,
    "PARTIAL": WARN, "SKIPPED": MUTED, "no_token": MUTED, "not_authorized": MUTED,
    "not_requested": MUTED, "NO_DATA": MUTED,
    "FAILED": BAD, "INTERRUPTED": BAD, "auth_failed": BAD, "UNHEALTHY": BAD,
}


class Style:
    def __init__(self, enabled: bool) -> None:
        self.on = enabled

    def __call__(self, text: str, *codes: str) -> str:
        if not self.on or not codes or not text:
            return text
        return f"\x1b[{';'.join(codes)}m{text}\x1b[0m"

    def badge(self, status: str, width: int = 0) -> str:
        label = status.replace("_", " ")
        dot = "●" if status not in ("SKIPPED", "no_token", "not_authorized", "not_requested",
                                    "NO_DATA") else "○"
        text = f"{dot} {label}"
        padded = text.ljust(width) if width else text
        return self(padded, STATUS_COLOURS.get(status, ""))


def colour_enabled(stream=None) -> bool:
    stream = stream or sys.stdout
    return stream.isatty() and os.environ.get("NO_COLOR") is None and \
        os.environ.get("TERM", "") != "dumb"


def visible_len(text: str) -> int:
    return len(ANSI_RE.sub("", text))


def pad(text: str, width: int, align: str = "<") -> str:
    gap = max(0, width - visible_len(text))
    return (" " * gap + text) if align == ">" else (text + " " * gap)


def term_width(default: int = 100) -> int:
    return max(60, min(140, shutil.get_terminal_size((default, 20)).columns))


def card(title: str, rows: list[tuple[str, str]], s: Style, right: str = "") -> str:
    """A rounded frame with a title and label/value rows."""
    width = min(term_width(), 96)
    inner = width - 4
    label_w = max((len(k) for k, _ in rows), default=0) + 2
    head = f"─ {s(title, BOLD, ACCENT)} "
    tail = f" {s(right, DIM)} ─" if right else "─"
    fill = width - 2 - visible_len(head) - visible_len(tail)
    out = [s("╭", DIM) + head + s("─" * max(0, fill), DIM) + tail + s("╮", DIM)]
    for key, value in rows:
        line = s(key.ljust(label_w), MUTED) + value
        if visible_len(line) > inner:
            line = ANSI_RE.sub("", line)[: inner - 1] + "…"
        out.append(s("│", DIM) + " " + pad(line, inner) + " " + s("│", DIM))
    out.append(s("╰" + "─" * (width - 2) + "╯", DIM))
    return "\n".join(out)


def table(headers: list[str], rows: list[list[str]], s: Style, align: str = "",
          title: str = "") -> str:
    """A framed table; `align` is one character per column ('<' or '>')."""
    align = align or "<" * len(headers)
    widths = [max([visible_len(h)] + [visible_len(r[i]) for r in rows])
              for i, h in enumerate(headers)]

    def line(left, mid, right):
        return s(left + mid.join("─" * (w + 2) for w in widths) + right, DIM)

    out = []
    if title:
        out.append(s(title, BOLD, ACCENT))
    out.append(line("╭", "┬", "╮"))
    out.append(s("│", DIM) + s("│", DIM).join(
        " " + pad(s(h, BOLD), w) + " " for h, w in zip(headers, widths)) + s("│", DIM))
    out.append(line("├", "┼", "┤"))
    for r in rows:
        out.append(s("│", DIM) + s("│", DIM).join(
            " " + pad(cell, w, a) + " " for cell, w, a in zip(r, widths, align)) + s("│", DIM))
    out.append(line("╰", "┴", "╯"))
    return "\n".join(out)


def smooth_bar(fraction: float, width: int, s: Style, colour: str) -> str:
    """Progress bar with eighth-block resolution."""
    fraction = max(0.0, min(1.0, fraction))
    eighths = int(round(fraction * width * 8))
    full, part = divmod(eighths, 8)
    partial = " ▏▎▍▌▋▊▉"[part] if part and full < width else ""
    bar = "█" * full + partial
    return s(bar, colour) + s("·" * (width - visible_len(bar)), DIM)

"""Selling Partner API transport: Login with Amazon tokens, throttling, retries.

Since October 2023 SP-API needs only the LWA access token (`x-amz-access-token`) - no AWS
SigV4 signing, no IAM role - so AWS keys in .env are not used.

One client per region worker. A region's refresh token comes from authorising the app in that
region's Seller Central; the same LWA client ID/secret serve every region.

Throttling: every 429 is retried after the wait Amazon implies - `Retry-After` if sent, else one
token interval from `x-amzn-RateLimit-Limit` (createReport and getReportDocument refill at one per
minute), never less than the exponential backoff. The createReport quota is shared with every
other job that uses this app for the same seller, so 429s on it are normal, not errors.
"""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path

import requests

from .. import __version__
from ..config.settings import LWA_TOKEN_URL, redact
from ..utils.logger import get_logger
from ..utils.retry import backoff, check_stop, sleep

log = get_logger("api")
TIMEOUT = (15, 90)                       # connect, read
USER_AGENT = f"iTrend-Cron-Scripts/amazon_sales_traffic/{__version__} (Language=Python)"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class AuthError(ApiError):
    """The refresh token or the app's authorisation was refused - a person must act."""


class QuotaExhausted(ApiError):
    """Still throttled after every retry - stop asking this region for now."""


class SpApiClient:
    def __init__(self, host: str, region: str, refresh_token: str, token_key: str,
                 client_id: str, client_secret: str, retry_count: int = 8,
                 secrets: tuple[str, ...] = ()) -> None:
        self.host = host
        self.region = region
        self.token_key = token_key
        self._refresh_token = refresh_token
        self._client_id = client_id
        self._client_secret = client_secret
        self.retry_count = retry_count
        self.secrets = secrets
        self.http = requests.Session()
        self.http.headers["user-agent"] = USER_AGENT
        self._token = ""
        self._token_expires = 0.0
        self._lock = threading.Lock()
        self.retries = 0                 # throttling/transient retries made (for sync history)

    # ── Login with Amazon ────────────────────────────────────────────────────
    def access_token(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._token and time.time() < self._token_expires - 120:
                return self._token
            for attempt in range(1, self.retry_count + 1):
                check_stop()
                try:
                    r = self.http.post(LWA_TOKEN_URL, timeout=TIMEOUT, data={
                        "grant_type": "refresh_token", "refresh_token": self._refresh_token,
                        "client_id": self._client_id, "client_secret": self._client_secret})
                except requests.RequestException as exc:
                    if attempt == self.retry_count:
                        raise ApiError(self._clean(f"Login with Amazon unreachable: {exc}")) from None
                    self.retries += 1
                    sleep(backoff(attempt))
                    continue
                if r.status_code == 200:
                    body = r.json()
                    self._token = body["access_token"]
                    self._token_expires = time.time() + int(body.get("expires_in", 3600))
                    return self._token
                if r.status_code == 429 or r.status_code >= 500:
                    self.retries += 1
                    sleep(backoff(attempt, base=5))
                    continue
                try:
                    body = r.json()
                    why = f"{body.get('error')}: {body.get('error_description')}"
                except ValueError:
                    why = r.text[:200]
                raise AuthError(self._clean(
                    f"Login with Amazon refused the {self.region.upper()} refresh token "
                    f"(HTTP {r.status_code}, {why}) - check SP_API_LWA_CLIENT_ID/SECRET and "
                    f"{self.token_key}"), status=r.status_code)
            raise ApiError("Login with Amazon kept failing")

    # ── one call ─────────────────────────────────────────────────────────────
    def request(self, method: str, path: str, *, params: dict | None = None,
                json: dict | None = None, throttle_floor: float = 2.0) -> dict:
        """One call. `throttle_floor`: shortest wait after a 429 when Amazon sends no rate
        header - 60 s for the 1/minute Reports operations, a couple of seconds elsewhere.

        Quota-limited operations (floor >= 30 s) get three times the attempts: their quota is
        shared with every other app/job of the seller, so waiting a few token intervals for our
        turn is normal - giving up after ~8 minutes would stop a whole region."""
        url = self.host + path
        throttle_attempts = self.retry_count * (3 if throttle_floor >= 30 else 1)
        throttled = 0
        renewed = False
        attempt = 0
        while True:
            attempt += 1
            check_stop()
            headers = {"x-amz-access-token": self.access_token(), "accept": "application/json"}
            try:
                r = self.http.request(method, url, params=params, json=json, headers=headers,
                                      timeout=TIMEOUT)
            except requests.RequestException as exc:
                if attempt >= self.retry_count:
                    raise ApiError(self._clean(f"{method} {path}: {exc}")) from None
                self.retries += 1
                wait = backoff(attempt)
                log.warning("SP-API %s %s: network error, retry %d/%d in %.0fs", method, path,
                            attempt, self.retry_count, wait)
                sleep(wait)
                continue

            if r.status_code in (401, 403) and not renewed:
                renewed = True                       # an expired token: renew once, retry
                self.access_token(force=True)
                attempt -= 1
                continue
            if r.status_code == 429:
                throttled += 1
            if r.status_code == 429 or r.status_code >= 500:
                limit = throttle_attempts if r.status_code == 429 else self.retry_count
                if (throttled if r.status_code == 429 else attempt) >= limit:
                    errors = _errors(r)
                    cls = QuotaExhausted if r.status_code == 429 else ApiError
                    raise cls(f"{method} {path}: HTTP {r.status_code} after {attempt} attempts"
                              f"{' - ' + errors if errors else ''}", status=r.status_code,
                              code="QuotaExceeded" if r.status_code == 429 else "")
                self.retries += 1
                wait = self._throttle_wait(r, attempt, throttle_floor) \
                    if r.status_code == 429 else \
                    backoff(attempt, base=5)
                log.info("SP-API %s on %s %s - retry %d/%d in %.0fs", r.status_code, method,
                         path.split("?")[0], throttled if r.status_code == 429 else attempt,
                         limit, wait)
                sleep(wait)
                continue
            if r.status_code >= 400:
                errors = _errors(r)
                message = f"{method} {path} -> HTTP {r.status_code}: {errors or r.text[:300]}"
                if r.status_code in (401, 403):
                    raise AuthError(self._clean(
                        message + f" - the {self.region.upper()} token ({self.token_key}) is not "
                                  f"authorised for this call/marketplace, or the app lacks the role"),
                        status=r.status_code)
                raise ApiError(self._clean(message), status=r.status_code,
                               code=_first_code(r))
            return r.json() if r.content else {}

    @staticmethod
    def _throttle_wait(r: requests.Response, attempt: int, floor: float = 2.0) -> float:
        retry_after = r.headers.get("Retry-After")
        if retry_after:
            try:
                return min(300.0, max(1.0, float(retry_after)))
            except ValueError:
                pass
        rate = r.headers.get("x-amzn-RateLimit-Limit")
        if floor >= 30 and not rate:
            # A token bucket refills on a clock: waiting longer than one interval only loses the
            # race for the next token to whoever else shares the quota. No exponential growth.
            return floor * random.uniform(1.0, 1.15)
        if rate:
            try:
                floor = min(120.0, 1.0 / float(rate))
            except (ValueError, ZeroDivisionError):
                pass
        return backoff(attempt, base=floor, cap=180.0, floor=floor)

    def download(self, url: str, dest: Path) -> int:
        """Stream a pre-signed report document URL (no SP-API token) to `dest`."""
        for attempt in range(1, self.retry_count + 1):
            check_stop()
            try:
                with self.http.get(url, stream=True, timeout=(15, 300)) as r:
                    if r.status_code != 200:
                        raise ApiError(f"report document download: HTTP {r.status_code}",
                                       status=r.status_code)
                    size = 0
                    with dest.open("wb") as fh:
                        for chunk in r.iter_content(chunk_size=1 << 16):
                            fh.write(chunk)
                            size += len(chunk)
                    return size
            except (requests.RequestException, ApiError) as exc:
                if attempt == self.retry_count or (isinstance(exc, ApiError)
                                                   and exc.status in (400, 403, 404)):
                    raise ApiError(self._clean(f"report document download failed: {exc}")) \
                        from None
                self.retries += 1
                sleep(backoff(attempt))
        raise ApiError("report document download failed")

    def _clean(self, text: str) -> str:
        return redact(text, self.secrets + (self._refresh_token, self._client_secret,
                                            self._token))


def _errors(r: requests.Response) -> str:
    try:
        errors = r.json().get("errors") or []
        return "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errors)
    except (ValueError, AttributeError):
        return ""


def _first_code(r: requests.Response) -> str:
    try:
        return (r.json().get("errors") or [{}])[0].get("code", "")
    except (ValueError, AttributeError, IndexError):
        return ""

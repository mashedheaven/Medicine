"""Optional household access code.

When ``MEDPI_ACCESS_CODE`` is set, browsers must enter it once; they then get a
signed cookie valid for a year. Changing the code signs everyone out. API clients
(Home Assistant, scripts) send the code in ``X-Access-Code`` or as a Bearer token.
Repeated wrong guesses from one address are slowed down exponentially.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time

from starlette.requests import Request

from ..config import Settings

COOKIE_NAME = "medpi_auth"
MAX_AGE = 365 * 24 * 3600


def _fingerprint(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()[:16]


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_token(settings: Settings, now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    payload = f"v1.{issued}.{_fingerprint(settings.access_code)}"
    return f"{payload}.{_sign(settings.resolve_secret_key(), payload)}"


def check_token(settings: Settings, token: str, now: float | None = None) -> bool:
    parts = (token or "").split(".")
    if len(parts) != 4 or parts[0] != "v1":
        return False
    payload = ".".join(parts[:3])
    if not hmac.compare_digest(parts[3], _sign(settings.resolve_secret_key(), payload)):
        return False
    if not hmac.compare_digest(parts[2], _fingerprint(settings.access_code)):
        return False
    try:
        issued = int(parts[1])
    except ValueError:
        return False
    now = now if now is not None else time.time()
    return issued <= now + 60 and now - issued < MAX_AGE


def code_matches(settings: Settings, candidate: str) -> bool:
    return bool(settings.access_code) and hmac.compare_digest(
        candidate.strip().encode(), settings.access_code.encode()
    )


def is_authenticated(request: Request, settings: Settings) -> bool:
    if not settings.access_code:
        return True
    if check_token(settings, request.cookies.get(COOKIE_NAME, "")):
        return True
    header = request.headers.get("x-access-code", "")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        header = header or auth[7:]
    return bool(header) and code_matches(settings, header)


class LoginThrottle:
    """Per-client exponential backoff after repeated wrong codes."""

    FREE_ATTEMPTS = 5

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}

    def wait_seconds(self, client: str, now: float | None = None) -> int:
        now = now or time.time()
        with self._lock:
            count, last = self._failures.get(client, (0, 0.0))
        if count < self.FREE_ATTEMPTS:
            return 0
        delay = min(3600, 30 * 2 ** (count - self.FREE_ATTEMPTS))
        return max(0, int(last + delay - now))

    def failed(self, client: str) -> None:
        with self._lock:
            count, _ = self._failures.get(client, (0, 0.0))
            self._failures[client] = (count + 1, time.time())

    def succeeded(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


throttle = LoginThrottle()

"""Errors raised by the muse.ai client, with user-facing (Traditional Chinese)
messages. The UI shows ``str(exc)``; ``kind`` lets the API map status codes.
"""

from __future__ import annotations


class MuseError(RuntimeError):
    """Base clase for every muse.ai failure."""

    kind = "muse_error"
    http_status = 502

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message)
        self.detail = detail


class MuseAuthError(MuseError):
    """Cookies missing, rejected or expired."""

    kind = "auth"
    http_status = 401


class MuseUnavailableError(MuseError):
    """The account's personal VM is asleep, restarting or refusing upgrades."""

    kind = "unavailable"
    http_status = 503


class MuseTimeoutError(MuseError):
    kind = "timeout"
    http_status = 504


class MuseGatewayError(MuseError):
    """The VM answered with a non-2xx application status."""

    kind = "gateway"
    http_status = 502

    def __init__(self, message: str, status: int = -1, payload: str = ""):
        super().__init__(message, detail=payload[:500] or None)
        self.gateway_status = status

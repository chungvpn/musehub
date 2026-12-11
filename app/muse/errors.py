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


class MuseTransportError(MuseUnavailableError):
    """The WebSocket tunnel to the VM died under us (peer reset / closed).

    MuseHub keeps one Noise WebSocket per account and Muse's gateway/VM edge
    can reset it mid-conversation, even while it is being polled. libcurl only
    notices on the next write, so the failure surfaces as
    ``Failed to WS_SEND, curl: (55) Send failure: Connection reset by peer``.

    ``stage`` says where it broke:

    * ``send`` -- nothing of this request reached the VM, so re-sending it on
      a fresh tunnel cannot duplicate anything.
    * ``recv`` -- the request had already been sent; only repeat it when the
      method is safe to repeat (a GET / idempotent write).
    """

    kind = "disconnected"
    http_status = 503

    def __init__(self, message: str, *, stage: str = "send"):
        super().__init__(message)
        self.stage = stage


class MuseGatewayError(MuseError):
    """The VM answered with a non-2xx application status."""

    kind = "gateway"
    http_status = 502

    def __init__(self, message: str, status: int = -1, payload: str = ""):
        super().__init__(message, detail=payload[:500] or None)
        self.gateway_status = status

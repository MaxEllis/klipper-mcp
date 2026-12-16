from __future__ import annotations


class ApiError(Exception):
    pass


class NotConfigured(ApiError):
    """A required setting (the printer's address) is missing."""


class NotReachable(ApiError):
    pass


class NoReply(ApiError):
    """The request reached Moonraker but no reply came back (read timeout or dropped connection).

    The printer may still be acting on it (a long macro such as homing holds the reply until it
    finishes), so a caller must check the printer's state instead of sending the request again."""


class BadRequest(ApiError):
    pass


class NotFound(ApiError):
    pass


class ServerError(ApiError):
    pass


class PrinterNotReady(ApiError):
    """Klipper is not in the 'ready' state; control refused."""


class Refused(ApiError):
    """A control request was refused by our own bounds (e.g. temperature ceiling)."""


def error_from_status(status: int, body: dict) -> ApiError:
    # Moonraker wraps errors as {"error": {"code": N, "message": "..."}}.
    err = body.get("error") if isinstance(body, dict) else None
    msg = err.get("message") if isinstance(err, dict) else None
    msg = msg or f"HTTP {status}"
    if status == 400:
        return BadRequest(msg)
    if status == 404:
        return NotFound(msg)
    return ServerError(msg)

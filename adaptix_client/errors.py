"""Typed errors with stable exit codes for headless/agent callers."""

from __future__ import annotations

ERROR_EXIT_CODES = {
    "ok": 0,
    "generic": 1,
    "usage": 2,
    "empty": 3,
    "auth": 4,
    "not_found": 5,
    "permission": 6,
    "rate_limited": 7,
    "retryable": 8,
    "timeout": 8,
    "connection": 8,
    "version_mismatch": 9,
    "config": 10,
    "blocked": 11,
    "input_required": 13,
    "cancelled": 130,
}

EXIT_CODE_BY_KIND = ERROR_EXIT_CODES


class AdaptixError(Exception):
    """Base error carrying a stable kind, exit code and optional remediation."""

    kind = "generic"
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        kind: str | None = None,
        hint: str | None = None,
        details: dict | None = None,
        retryable: bool | None = None,
        exit_code: int | None = None,
        http_status: int | None = None,
    ):
        super().__init__(message)
        self.message = str(message)
        if kind is not None:
            self.kind = kind
        if retryable is not None:
            self.retryable = bool(retryable)
        self.hint = hint
        self.details = details or {}
        if http_status is not None:
            self.details.setdefault("http_status", http_status)
        if exit_code is not None:
            self.exit_code = int(exit_code)
        else:
            self.exit_code = ERROR_EXIT_CODES.get(self.kind, 1)

    def to_dict(self) -> dict:
        body = {"kind": self.kind, "message": self.message}
        if self.hint:
            body["hint"] = self.hint
        if self.retryable:
            body["retryable"] = True
        if self.details:
            body["details"] = self.details
        body.setdefault("exit_code", self.exit_code)
        return {"error": body}


class UsageError(AdaptixError):
    kind = "usage"


class ConfigError(AdaptixError):
    kind = "config"


class AuthError(AdaptixError):
    kind = "auth"


class NotFoundError(AdaptixError):
    kind = "not_found"


class PermissionDeniedError(AdaptixError):
    kind = "permission"


class RateLimitError(AdaptixError):
    kind = "rate_limited"
    retryable = True


class RetryableError(AdaptixError):
    kind = "retryable"
    retryable = True


class AdaptixTimeoutError(AdaptixError):
    kind = "timeout"
    retryable = True


class AdaptixConnectionError(AdaptixError):
    kind = "connection"
    retryable = True


class VersionMismatchError(AdaptixError):
    kind = "version_mismatch"


class BlockedError(AdaptixError):
    kind = "blocked"


class CancelledError(AdaptixError):
    kind = "cancelled"


class ServerError(AdaptixError):
    kind = "generic"


class ProtocolError(AdaptixError):
    kind = "generic"
    retryable = False


def classify_server_message(message: str, http_status: int | None = None) -> tuple[str, str | None]:
    """Map a server error string to (kind, hint)."""
    msg = (message or "").strip()
    low = msg.lower()

    if http_status == 429 or "rate limit" in low or "too many" in low:
        return "rate_limited", "Wait briefly and retry the command."
    if (
        "incorrect password" in low
        or "invalid token" in low
        or "authorization token required" in low
        or "refresh token" in low
        or "invalid or expired otp" in low
        or "client already connected" in low
        or "user already connected" in low
    ):
        hint = "Check --username/--password or ADAPTIX_USERNAME/ADAPTIX_PASSWORD."
        if "already connected" in low:
            hint = (
                "The server allows one WebSocket per username. Close the other "
                "client or use a separate operator account."
            )
        return "auth", hint
    if "not found" in low or "does not exist" in low or "doesn't exist" in low or "no such" in low:
        return "not_found", "List the relevant resources to find a valid name or ID."
    if "not active" in low or "not allowed" in low or "permission" in low or "denied" in low:
        return "permission", "Check agent state or operator permissions."
    if (
        "invalid" in low
        or "required" in low
        or "must be" in low
        or "unknown command" in low
        or "parse error" in low
        or "cannot read file" in low
    ):
        return "usage", "Check the argument values and command syntax."
    if "timeout" in low or "timed out" in low:
        return "timeout", "Retry or increase --timeout/--wait-timeout."
    if http_status and http_status >= 500:
        return "retryable", "The server returned a transient error; retry the request."
    return "generic", None


def server_error(
    message: str,
    *,
    http_status: int | None = None,
    details: dict | None = None,
) -> ServerError:
    kind, hint = classify_server_message(message, http_status)
    cls = {
        "auth": AuthError,
        "not_found": NotFoundError,
        "permission": PermissionDeniedError,
        "usage": UsageError,
        "timeout": AdaptixTimeoutError,
        "retryable": RetryableError,
        "rate_limited": RateLimitError,
    }.get(kind, ServerError)
    err = cls(message, hint=hint, details=details, http_status=http_status)
    if kind == "usage":
        err.kind = "usage"
    return err

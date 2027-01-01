"""The error taxonomy of the CLI contract (section 4.10): one class per exit-code class.

Every error carries a stable `code`, a human message and JSON `details`; the CLI prints them as one
object and exits with the class's `exit_code`.
"""

from typing import Any


class AutoresearchError(Exception):
    """Base of every reported error; the class decides the exit code."""

    exit_code = 1

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details or {})


class UsageError(AutoresearchError):
    exit_code = 2


class RefusedError(AutoresearchError):
    exit_code = 3


class ConfigError(AutoresearchError):
    exit_code = 4


class RejectedError(AutoresearchError):
    exit_code = 5


class LedgerCorruptError(AutoresearchError):
    exit_code = 6


class BudgetError(AutoresearchError):
    exit_code = 7


class ExternalError(AutoresearchError):
    exit_code = 8


class LockTimeoutError(AutoresearchError):
    exit_code = 9


class StoppedBySignalError(AutoresearchError):
    """`run` stopped by SIGINT, SIGTERM or SIGHUP: exit 128 + the signal number, as a shell reports it."""

    def __init__(self, number: int) -> None:
        super().__init__("interrupted", f"stopped by signal {number}", {"signal": number})
        self.exit_code = 128 + number


def error_payload(exc: AutoresearchError) -> dict[str, Any]:
    """The `error` member of a failure object."""
    return {"code": exc.code, "message": str(exc), "details": exc.details}

"""Error definitions for RemoteGear."""

from __future__ import annotations

from typing import Any


class RemoteGearError(Exception):
    """Base exception for all RemoteGear errors."""

    def __init__(self, message: str, diagnostic: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.diagnostic = diagnostic or {}

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "error": self.message,
            "error_type": self.__class__.__name__,
        }
        if self.diagnostic:
            result["diagnostic"] = self.diagnostic
        return result


# Compatibility alias for existing callers and tests.
GitPlusError = RemoteGearError


class APIError(RemoteGearError):
    """Raised when GitHub REST or GraphQL API encounters an error."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        diagnostic: dict[str, Any] | None = None,
    ) -> None:
        diag = diagnostic or {}
        if status_code is not None:
            diag["status_code"] = status_code
        super().__init__(message, diag)
        self.status_code = status_code


class RevisionMismatchError(RemoteGearError):
    """Raised when expected_head does not match the actual PR head SHA."""

    def __init__(
        self,
        expected: str,
        actual: str,
        message: str | None = None,
        *,
        revision: str = "head",
    ) -> None:
        if revision not in {"head", "base"}:
            raise ValueError("Unsupported revision type.")
        msg = message or f"PR {revision} revision mismatch: expected {expected}, found {actual}."
        diagnostic = {
            "revision": revision,
            f"expected_{revision}": expected,
            f"actual_{revision}": actual,
        }
        super().__init__(msg, diagnostic)
        self.expected = expected
        self.actual = actual


class ValidationError(RemoteGearError):
    """Raised on invalid input parameters, malformed diffs, or invalid SHAs."""


class SecurityError(RemoteGearError):
    """Raised when an operation violates security boundaries."""


class GitOperationError(RemoteGearError):
    """Raised when an isolated local git operation fails."""

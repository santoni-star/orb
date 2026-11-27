"""Explicit invariant errors for ORB reversibility, isolation, locking, and subagent contracts."""

from __future__ import annotations


class ObertInvariantError(RuntimeError):
    """Base error for ORB invariant violations."""


class BackupMissingError(ObertInvariantError):
    """Raised when write/rollback is attempted without a valid backup."""


class EditWithoutReadError(ObertInvariantError):
    """Raised when edit is called on a file that has not been read first."""


class TeardownIncompleteError(ObertInvariantError):
    """Raised when plugin teardown fails to restore state or release resources."""


class FileLockError(ObertInvariantError):
    """Raised when a file lock cannot be acquired within the timeout."""


class SubagentFormatError(ObertInvariantError):
    """Raised when a subagent result is missing required fields (status, result, files_touched)."""


class WeakValidationRulesError(ObertInvariantError):
    """Raised when generated validation_rules are empty or fail the second-pass review."""


class BlindWriteError(ObertInvariantError):
    """Raised when write is called repeatedly on a failing path without an intervening edit."""


class AdmittingError(ObertInvariantError):
    """Raised when a tool call does not address any active admitted failed rule."""

"""Why a long-running process stops. The messages are for the operator."""

from __future__ import annotations


class StartupRefused(Exception):
    """The process must not run as it is configured."""


class LockLost(Exception):
    """Another process of the same kind may be running: this one stops at once."""


class ModeChanged(Exception):
    """The mode changed in the database: the process restarts in the new mode."""

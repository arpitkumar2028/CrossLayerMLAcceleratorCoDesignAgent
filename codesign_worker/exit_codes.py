"""Typed process exit codes for `codesign-worker`."""

from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    """Canonical worker exit contract consumed by CI, APIs, and orchestrators."""

    PASS = 0
    ERROR = 1
    GUARDRAIL_BLOCK = 2
    PPA_REGRESSION = 3
    TIMEOUT = 4
    PARSE_ERROR = 5

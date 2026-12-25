"""Standalone installable EDA worker library (`codesign-worker`)."""

from codesign_worker.exit_codes import ExitCode
from codesign_worker.security import build_ro_pdk_mount, run_hardened, validate_command

__version__ = "1.0.0"

__all__ = [
    "ExitCode",
    "__version__",
    "build_ro_pdk_mount",
    "run_hardened",
    "validate_command",
]

"""Hardened subprocess execution and read-only PDK mount helpers.

Security contract:
- NEVER invokes `shell=True`.
- Accepts only non-empty `list[str]` argv sequences.
- Rejects direct shell-wrapper binaries (`sh -c`, `bash -c`, `cmd /c`, `powershell -c`).
- Enforces explicit wall-clock timeouts with process kill on overrun.
- Constructs read-only (`:ro`) Docker bind-mount specs for `PDK_ROOT`.
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from codesign_worker.exit_codes import ExitCode

_SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh"})
_SHELL_EXEC_FLAGS = frozenset({"-c", "-lc", "/c", "-command", "-encodedcommand"})


class SecurityViolation(ValueError):
    """Raised when a worker command violates subprocess hardening rules."""


@dataclass(frozen=True)
class HardenedResult:
    exit_code: ExitCode
    returncode: int | None
    timed_out: bool
    wall_time_s: float
    command: list[str]
    stdout: str
    stderr: str
    error: str | None = None


def validate_command(cmd: object, *, allow_shell_wrappers: bool = False) -> list[str]:
    """Validate that `cmd` is a safe argv list with no shell injection surface."""
    if not isinstance(cmd, (list, tuple)) or not cmd:
        raise SecurityViolation("Command must be a non-empty list[str] (shell=True is forbidden).")
    argv = list(cmd)
    if not all(isinstance(part, str) and "\x00" not in part for part in argv):
        raise SecurityViolation("Every command argument must be a NUL-free string.")
    if not argv[0].strip():
        raise SecurityViolation("Command executable must be non-empty.")

    exe = Path(argv[0]).name.lower()
    if not allow_shell_wrappers and exe in _SHELL_WRAPPERS:
        lower_args = {a.lower() for a in argv[1:]}
        if lower_args & _SHELL_EXEC_FLAGS:
            raise SecurityViolation(f"Direct shell wrapper execution is forbidden: {argv[0]!r}")
    return argv


def build_ro_pdk_mount(pdk_root: Path | str, container_path: str = "/pdk") -> list[str]:
    """Return hardened Docker `-v` flags mounting `PDK_ROOT` strictly read-only."""
    src = Path(pdk_root).expanduser().resolve()
    dst = container_path.strip()
    if not dst.startswith("/"):
        raise SecurityViolation(f"Container PDK mount path must be absolute, got {container_path!r}")
    return ["-v", f"{src}:{dst}:ro"]


def build_airgapped_docker_flags(
    pdk_root: Path | str,
    *,
    seccomp_profile: Path | str = "security/seccomp-eda.json",
    uid: int = 10001,
    gid: int = 10001,
    tmpfs_size: str = "512m",
) -> list[str]:
    """Return hardened Docker runtime flags for untrusted/air-gapped EDA execution.

    Enforces: disabled egress (`--network none`), non-root UID/GID, seccomp profile,
    dropped Linux capabilities, `no-new-privileges`, read-only rootfs, and `:ro` PDK mount.
    """
    seccomp_path = Path(seccomp_profile).resolve()
    return [
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--security-opt",
        f"seccomp={seccomp_path}",
        "--user",
        f"{uid}:{gid}",
        "--tmpfs",
        f"/tmp:rw,noexec,nosuid,size={tmpfs_size}",
        *build_ro_pdk_mount(pdk_root, "/pdk"),
    ]


def run_hardened(
    cmd: list[str],
    *,
    cwd: Path | str = ".",
    timeout_s: float = 300.0,
    env: dict[str, str] | None = None,
    allow_shell_wrappers: bool = False,
) -> HardenedResult:
    """Execute `cmd` strictly with `shell=False`, timeout enforcement, and typed ExitCode."""
    argv = validate_command(cmd, allow_shell_wrappers=allow_shell_wrappers)
    if timeout_s <= 0:
        raise SecurityViolation("timeout_s must be positive.")

    work_dir = Path(cwd).resolve()
    if not work_dir.is_dir():
        raise SecurityViolation(f"Working directory does not exist: {work_dir}")

    run_env = os.environ.copy() if env is None else dict(env)
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(work_dir),
            env=run_env,
            shell=False,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        elapsed = round(time.monotonic() - start, 4)
        code = ExitCode.PASS if proc.returncode == 0 else ExitCode.ERROR
        return HardenedResult(
            exit_code=code,
            returncode=proc.returncode,
            timed_out=False,
            wall_time_s=elapsed,
            command=argv,
            stdout=proc.stdout,
            stderr=proc.stderr,
            error=None if proc.returncode == 0 else f"Command exited with status {proc.returncode}",
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - start, 4)
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return HardenedResult(
            exit_code=ExitCode.TIMEOUT,
            returncode=None,
            timed_out=True,
            wall_time_s=elapsed,
            command=argv,
            stdout=out,
            stderr=err,
            error=f"Command timed out after {timeout_s}s",
        )
    except FileNotFoundError as exc:
        elapsed = round(time.monotonic() - start, 4)
        return HardenedResult(
            exit_code=ExitCode.ERROR,
            returncode=None,
            timed_out=False,
            wall_time_s=elapsed,
            command=argv,
            stdout="",
            stderr=str(exc),
            error=f"Executable not found: {argv[0]}",
        )

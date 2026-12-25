"""Deterministic `evidence_pack.tar.gz` exporter and cryptographic verifier.

Each bundle captures:
  - manifest.json       (run metadata, metrics, SHA-256 of every file inside bundle)
  - diff.patch          (unified diff applied by candidate)
  - diff.sha256         (SHA-256 digest of diff.patch)
  - guardrails.json     (all guardrail verdicts + overall summary)
  - llm_digests.json    (prompt/response SHA-256 digests + model/provider metadata; no raw secrets)
  - logs/<relpath>      (collected .gds, .def, .spef, .rpt, .log, .json, .lef, .v artifacts)
"""

from __future__ import annotations

import gzip
import io
import json
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codesign_worker.redaction import redact_bytes, redact_secrets
from codesign_worker.storage import (
    ALLOWED_ARTIFACT_SUFFIXES,
    ArtifactStore,
    StoredObject,
    sha256_bytes,
)

SCHEMA_VERSION = "1.0"
REQUIRED_MEMBERS = (
    "manifest.json",
    "diff.patch",
    "diff.sha256",
    "guardrails.json",
    "llm_digests.json",
)


@dataclass(frozen=True)
class EvidenceBundleResult:
    bundle_path: Path | None
    bundle_sha256: str
    bundle_size_bytes: int
    file_count: int
    manifest: dict[str, Any]
    stored_object: StoredObject | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_path": str(self.bundle_path) if self.bundle_path else None,
            "bundle_sha256": self.bundle_sha256,
            "bundle_size_bytes": self.bundle_size_bytes,
            "file_count": self.file_count,
            "storage_uri": self.stored_object.uri if self.stored_object else None,
            "storage_key": self.stored_object.key if self.stored_object else None,
            "schema_version": self.manifest["schema_version"],
            "run_id": self.manifest["run_id"],
            "diff_sha256": self.manifest["diff_sha256"],
            "llm_prompt_digest": self.manifest["llm_prompt_digest"],
            "llm_response_digest": self.manifest["llm_response_digest"],
            "guardrail_summary": self.manifest["guardrail_summary"],
        }


def compute_text_digest(text: str | None) -> str:
    return sha256_bytes((text or "").encode("utf-8"))


def _canonical_json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _add_tar_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def _is_collectible_artifact(path: Path) -> bool:
    name = path.name.lower()
    if name == "evidence_pack.tar.gz":
        return False
    return any(name.endswith(sfx) for sfx in ALLOWED_ARTIFACT_SUFFIXES)


def collect_artifact_files(log_dir: Path | str | None) -> dict[str, bytes]:
    """Collect safe regular artifact files under `log_dir` keyed as `logs/<relpath>`."""
    if log_dir is None:
        return {}
    root = Path(log_dir).resolve()
    if not root.exists():
        return {}
    collected: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            rel = p.resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        if _is_collectible_artifact(p):
            collected[f"logs/{rel}"] = p.read_bytes()
    return collected


def build_evidence_bundle(
    *,
    run_id: int | str,
    status: str,
    stage: str,
    config: dict[str, Any] | None = None,
    proxy_metrics: dict[str, Any] | None = None,
    signoff_metrics: dict[str, Any] | None = None,
    sweep_id: int | None = None,
    worker_id: str | None = None,
    git_branch: str | None = None,
    git_commit: str | None = None,
    diff_text: str = "",
    guardrail_events: list[dict[str, Any]] | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    llm_prompt_text: str | None = None,
    llm_response_text: str | None = None,
    llm_prompt_digest: str | None = None,
    llm_response_digest: str | None = None,
    log_dir: Path | str | None = None,
    extra_logs: dict[str, bytes] | None = None,
    output_path: Path | str | None = None,
    store: ArtifactStore | None = None,
    storage_key: str | None = None,
) -> EvidenceBundleResult:
    """Create a deterministic, SHA-256-indexed `evidence_pack.tar.gz` bundle (secrets redacted)."""
    diff_bytes = redact_secrets(diff_text).encode("utf-8")
    diff_sha = sha256_bytes(diff_bytes)

    events = list(guardrail_events or [])
    block_count = sum(1 for e in events if e.get("severity") == "block")
    warn_count = sum(1 for e in events if e.get("severity") == "warn")
    guardrail_summary = {
        "total_events": len(events),
        "block_count": block_count,
        "warn_count": warn_count,
        "passed": block_count == 0,
    }
    guardrails_payload = {"summary": guardrail_summary, "events": events}

    # Only store SHA-256 digests of prompts/responses — never raw secrets/keys
    p_digest = llm_prompt_digest or compute_text_digest(llm_prompt_text)
    r_digest = llm_response_digest or compute_text_digest(llm_response_text)
    llm_payload = {
        "provider": llm_provider or "offline_heuristic",
        "model": llm_model or "none",
        "prompt_sha256": p_digest,
        "response_sha256": r_digest,
        "prompt_provided": llm_prompt_text is not None,
        "response_provided": llm_response_text is not None,
    }

    members: dict[str, tuple[bytes, str]] = {
        "diff.patch": (diff_bytes, "diff"),
        "diff.sha256": (f"{diff_sha}  diff.patch\n".encode("utf-8"), "diff_hash"),
        "guardrails.json": (_canonical_json_bytes(guardrails_payload), "guardrails"),
        "llm_digests.json": (_canonical_json_bytes(llm_payload), "llm_digest"),
    }

    for arcname, content in sorted(collect_artifact_files(log_dir).items()):
        members[arcname] = (redact_bytes(content), "artifact")

    if extra_logs:
        for rel_name, content in sorted(extra_logs.items()):
            clean = rel_name.lstrip("/").replace("\\", "/")
            if ".." in clean.split("/") or not clean:
                raise ValueError(f"Unsafe extra log name: {rel_name!r}")
            arcname = clean if clean.startswith("logs/") else f"logs/{clean}"
            members[arcname] = (redact_bytes(content), "artifact")

    files_index: dict[str, dict[str, Any]] = {}
    for arcname in sorted(members):
        data, kind = members[arcname]
        files_index[arcname] = {
            "sha256": sha256_bytes(data),
            "size_bytes": len(data),
            "kind": kind,
        }

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "sweep_id": sweep_id,
        "worker_id": worker_id,
        "status": status,
        "stage": stage,
        "git_branch": git_branch,
        "git_commit": git_commit,
        "diff_sha256": diff_sha,
        "llm_prompt_digest": p_digest,
        "llm_response_digest": r_digest,
        "guardrail_summary": guardrail_summary,
        "config": config or {},
        "proxy_metrics": proxy_metrics,
        "signoff_metrics": signoff_metrics,
        "files": files_index,
    }
    manifest_bytes = _canonical_json_bytes(manifest)

    # Deterministic gzip stream (mtime=0) wrapping deterministic tar stream
    buf = io.BytesIO()
    with gzip.GzipFile(filename="evidence_pack.tar", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            _add_tar_bytes(tar, "manifest.json", manifest_bytes)
            for arcname in sorted(members):
                _add_tar_bytes(tar, arcname, members[arcname][0])
    bundle_bytes = buf.getvalue()
    bundle_sha = sha256_bytes(bundle_bytes)

    out_path: Path | None = None
    if output_path is not None:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(bundle_bytes)

    stored: StoredObject | None = None
    if store is not None:
        key = storage_key or (
            f"sweeps/{sweep_id}/runs/{run_id}/evidence_pack.tar.gz"
            if sweep_id is not None
            else f"runs/{run_id}/evidence_pack.tar.gz"
        )
        stored = store.put_bytes(key, bundle_bytes, content_type="application/gzip")

    return EvidenceBundleResult(
        bundle_path=out_path,
        bundle_sha256=bundle_sha,
        bundle_size_bytes=len(bundle_bytes),
        file_count=len(members) + 1,
        manifest=manifest,
        stored_object=stored,
    )


def verify_evidence_bundle(source: Path | str | bytes) -> dict[str, Any]:
    """Verify tarball integrity, safe paths, required files, and every SHA-256 digest."""
    raw = source if isinstance(source, (bytes, bytearray)) else Path(source).read_bytes()
    errors: list[str] = []
    members_data: dict[str, bytes] = {}

    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for member in tar.getmembers():
                name = member.name
                if name.startswith("/") or ".." in name.split("/") or "\\" in name:
                    errors.append(f"Unsafe archive path: {name!r}")
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    errors.append(f"Non-regular archive member disallowed: {name!r}")
                    continue
                extracted = tar.extractfile(member)
                if extracted is None:
                    errors.append(f"Unreadable archive member: {name!r}")
                    continue
                members_data[name] = extracted.read()
    except (tarfile.TarError, gzip.BadGzipFile, OSError) as exc:
        return {"valid": False, "errors": [f"Corrupt tar.gz archive: {exc}"], "file_count": 0}

    for req in REQUIRED_MEMBERS:
        if req not in members_data:
            errors.append(f"Missing required member: {req}")

    if "manifest.json" not in members_data:
        return {"valid": False, "errors": errors, "file_count": len(members_data)}

    try:
        manifest = json.loads(members_data["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"valid": False, "errors": [f"Invalid manifest.json: {exc}"], "file_count": len(members_data)}

    indexed_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
    for arcname, meta in indexed_files.items():
        if arcname not in members_data:
            errors.append(f"Indexed file missing from archive: {arcname}")
            continue
        actual_bytes = members_data[arcname]
        actual_sha = sha256_bytes(actual_bytes)
        if actual_sha != meta.get("sha256"):
            errors.append(
                f"SHA-256 mismatch for {arcname}: expected {meta.get('sha256')}, got {actual_sha}"
            )
        if len(actual_bytes) != meta.get("size_bytes"):
            errors.append(
                f"Size mismatch for {arcname}: expected {meta.get('size_bytes')}, got {len(actual_bytes)}"
            )

    unexpected = sorted(set(members_data) - set(indexed_files) - {"manifest.json"})
    if unexpected:
        errors.append(f"Unexpected unindexed members: {unexpected}")

    # Cross-check diff.sha256 matches diff.patch and manifest
    if "diff.patch" in members_data and "diff.sha256" in members_data:
        computed_diff = sha256_bytes(members_data["diff.patch"])
        recorded_diff = members_data["diff.sha256"].decode("utf-8").strip().split()[0]
        if computed_diff != recorded_diff or computed_diff != manifest.get("diff_sha256"):
            errors.append("diff.sha256 does not match diff.patch / manifest.json")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "bundle_sha256": sha256_bytes(bytes(raw)),
        "file_count": len(members_data),
        "run_id": manifest.get("run_id"),
        "sweep_id": manifest.get("sweep_id"),
        "status": manifest.get("status"),
        "schema_version": manifest.get("schema_version"),
        "diff_sha256": manifest.get("diff_sha256"),
        "llm_prompt_digest": manifest.get("llm_prompt_digest"),
        "llm_response_digest": manifest.get("llm_response_digest"),
        "guardrail_summary": manifest.get("guardrail_summary"),
    }

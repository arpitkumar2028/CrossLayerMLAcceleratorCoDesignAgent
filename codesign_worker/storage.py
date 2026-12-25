"""Object-storage adapters (local filesystem or S3-compatible / MinIO) for EDA artifacts.

Stores GDSII, DEF, SPEF, .rpt, .log, diffs, and evidence_pack.tar.gz with
SHA-256 verification and strict key sanitization (blocks path traversal).
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ALLOWED_ARTIFACT_SUFFIXES = (
    ".gds",
    ".def",
    ".spef",
    ".rpt",
    ".log",
    ".json",
    ".patch",
    ".sha256",
    ".lef",
    ".odb",
    ".v",
    ".sv",
    ".sdc",
    ".tar.gz",
    ".gz",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sanitize_key(key: str) -> str:
    """Validate and normalize a storage object key, rejecting traversal attempts."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Artifact key must be a non-empty string.")
    if "\x00" in key or "\\" in key:
        raise ValueError(f"Invalid character in artifact key: {key!r}")
    if key.startswith("/"):
        raise ValueError(f"Artifact key must be relative, got: {key!r}")
    parts = [p for p in key.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"Unsafe path segment in artifact key: {key!r}")
    return "/".join(parts)


def guess_content_type(key: str) -> str:
    if key.endswith(".tar.gz"):
        return "application/gzip"
    if key.endswith(".json"):
        return "application/json"
    if key.endswith((".rpt", ".log", ".patch", ".sha256", ".def", ".spef", ".lef", ".v", ".sv", ".sdc")):
        return "text/plain; charset=utf-8"
    guessed, _ = mimetypes.guess_type(key)
    return guessed or "application/octet-stream"


@dataclass(frozen=True)
class StoredObject:
    uri: str
    key: str
    sha256: str
    size_bytes: int
    backend: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "key": self.key,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "backend": self.backend,
        }


class ArtifactStore(ABC):
    """Abstract object storage interface for EDA artifacts and evidence bundles."""

    backend: str

    @abstractmethod
    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> StoredObject:
        """Store raw bytes atomically and return content-addressed metadata."""

    def put_file(self, key: str, local_path: Path | str, *, content_type: str | None = None) -> StoredObject:
        path = Path(local_path)
        data = path.read_bytes()
        return self.put_bytes(key, data, content_type=content_type or guess_content_type(key))

    @abstractmethod
    def get_bytes(self, key: str) -> bytes:
        """Read object bytes."""

    def download_file(self, key: str, dest_path: Path | str) -> Path:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.get_bytes(key))
        return dest

    @abstractmethod
    def exists(self, key: str) -> bool:
        """Check whether an object exists."""

    @abstractmethod
    def list_keys(self, prefix: str = "") -> list[str]:
        """List stored object keys under `prefix` in sorted order."""

    def sha256(self, key: str) -> str:
        return sha256_bytes(self.get_bytes(key))


class LocalArtifactStore(ArtifactStore):
    """Atomic filesystem-backed artifact store (safe for concurrent writers)."""

    backend = "local"

    def __init__(self, root: Path | str = "runs/artifacts") -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        clean = sanitize_key(key)
        target = (self.root / clean).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Key escapes artifact root: {key!r}") from exc
        return target

    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> StoredObject:
        _ = content_type
        clean = sanitize_key(key)
        target = self._resolve(clean)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = sha256_bytes(data)

        # Atomic write via temp file in same directory + os.replace()
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        return StoredObject(
            uri=f"file://{target.as_posix()}",
            key=clean,
            sha256=digest,
            size_bytes=len(data),
            backend=self.backend,
        )

    def get_bytes(self, key: str) -> bytes:
        target = self._resolve(key)
        if not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {key!r}")
        return target.read_bytes()

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def list_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = sanitize_key(prefix) if prefix else ""
        base = self._resolve(clean_prefix) if clean_prefix else self.root
        if not base.exists():
            return []
        if base.is_file():
            return [clean_prefix]
        out: list[str] = []
        for p in sorted(base.rglob("*")):
            if p.is_file() and not p.name.startswith(".tmp_"):
                out.append(p.relative_to(self.root).as_posix())
        return out


class S3ArtifactStore(ArtifactStore):
    """S3-compatible object store adapter (MinIO, AWS S3, Cloudflare R2, Backblaze B2)."""

    backend = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None = None,
        region_name: str = "us-east-1",
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        create_bucket: bool = False,
        client: Any | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("S3 bucket name is required.")
        self.bucket = bucket
        self.endpoint_url = endpoint_url
        if client is not None:
            self._client = client
        else:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint_url or None,
                region_name=region_name,
                aws_access_key_id=access_key_id or None,
                aws_secret_access_key=secret_access_key or None,
                config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
            )
        if create_bucket:
            self.ensure_bucket()

    def ensure_bucket(self) -> None:
        from botocore.exceptions import ClientError

        try:
            self._client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchBucket", "NotFound"):
                self._client.create_bucket(Bucket=self.bucket)
            else:
                raise

    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> StoredObject:
        clean = sanitize_key(key)
        digest = sha256_bytes(data)
        self._client.put_object(
            Bucket=self.bucket,
            Key=clean,
            Body=data,
            ContentType=content_type or guess_content_type(clean),
            Metadata={"sha256": digest},
        )
        return StoredObject(
            uri=f"s3://{self.bucket}/{clean}",
            key=clean,
            sha256=digest,
            size_bytes=len(data),
            backend=self.backend,
        )

    def get_bytes(self, key: str) -> bytes:
        clean = sanitize_key(key)
        resp = self._client.get_object(Bucket=self.bucket, Key=clean)
        body = resp["Body"]
        return body.read() if hasattr(body, "read") else bytes(body)

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        clean = sanitize_key(key)
        try:
            self._client.head_object(Bucket=self.bucket, Key=clean)
            return True
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def list_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = sanitize_key(prefix) if prefix else ""
        keys: list[str] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": clean_prefix}
            if token:
                kwargs["ContinuationToken"] = token
            resp = self._client.list_objects_v2(**kwargs)
            for item in resp.get("Contents", []):
                keys.append(str(item["Key"]))
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
        return sorted(keys)


def build_artifact_store(
    backend: str | None = None,
    *,
    local_root: Path | str | None = None,
    bucket: str | None = None,
    endpoint_url: str | None = None,
    region_name: str | None = None,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    create_bucket: bool | None = None,
) -> ArtifactStore:
    """Factory selecting LocalArtifactStore or S3ArtifactStore from args/env."""
    selected = (backend or os.environ.get("ARTIFACT_STORE_BACKEND") or "local").strip().lower()
    if selected == "local":
        root = local_root or os.environ.get("ARTIFACT_LOCAL_ROOT") or "runs/artifacts"
        return LocalArtifactStore(root)
    if selected in ("s3", "minio"):
        auto_create = (
            create_bucket
            if create_bucket is not None
            else os.environ.get("S3_AUTO_CREATE_BUCKET", "1").lower() in ("1", "true", "yes")
        )
        return S3ArtifactStore(
            bucket=bucket or os.environ.get("S3_BUCKET", "codesign-artifacts"),
            endpoint_url=endpoint_url or os.environ.get("S3_ENDPOINT_URL") or None,
            region_name=region_name or os.environ.get("S3_REGION", "us-east-1"),
            access_key_id=access_key_id or os.environ.get("S3_ACCESS_KEY_ID") or None,
            secret_access_key=secret_access_key or os.environ.get("S3_SECRET_ACCESS_KEY") or None,
            create_bucket=auto_create,
        )
    raise ValueError(f"Unsupported ARTIFACT_STORE_BACKEND: {selected!r} (expected 'local' or 's3').")

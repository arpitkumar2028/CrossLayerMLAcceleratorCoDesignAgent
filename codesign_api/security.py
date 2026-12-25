"""API key hashing, RBAC enforcement, and per-organization quota checks."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import Engine, func, select

from memory.engine import session_scope
from memory.models import ApiKey, Organization, Run

ROLE_RANK: dict[str, int] = {
    "viewer": 1,
    "engineer": 2,
    "admin": 3,
}


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Generate `(raw_key, key_prefix, key_hash)` — only store hash & prefix in DB."""
    raw = "csk_" + secrets.token_urlsafe(28)
    return raw, raw[:12], hash_api_key(raw)


@dataclass(frozen=True)
class Principal:
    key_id: int
    org_id: int
    org_slug: str
    org_name: str
    role: str
    max_runs_per_day: int
    max_concurrent_jobs: int

    def has_role(self, minimum_role: str) -> bool:
        return ROLE_RANK.get(self.role, 0) >= ROLE_RANK.get(minimum_role, 99)


def _extract_raw_key(x_api_key: str | None, authorization: str | None) -> str | None:
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        tok = authorization[7:].strip()
        if tok:
            return tok
    return None


def resolve_principal(engine: Engine, raw_key: str | None) -> Principal | None:
    if not raw_key:
        return None
    digest = hash_api_key(raw_key)
    with session_scope(engine) as session:
        row = session.execute(
            select(ApiKey, Organization)
            .join(Organization, ApiKey.org_id == Organization.org_id)
            .where(ApiKey.key_hash == digest, ApiKey.revoked.is_(False))
        ).first()
        if row is None:
            return None
        key_obj, org_obj = row
        key_obj.last_used_at = datetime.now(timezone.utc)
        return Principal(
            key_id=key_obj.key_id,
            org_id=org_obj.org_id,
            org_slug=org_obj.slug,
            org_name=org_obj.name,
            role=key_obj.role,
            max_runs_per_day=org_obj.max_runs_per_day,
            max_concurrent_jobs=org_obj.max_concurrent_jobs,
        )


def require_role(minimum_role: str = "viewer"):
    """FastAPI dependency enforcing API-key authentication + minimum RBAC role."""

    def _dep(
        request: Request,
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> Principal:
        engine: Engine = request.app.state.engine
        raw = _extract_raw_key(x_api_key, authorization)
        principal = resolve_principal(engine, raw)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Valid API key required (X-API-Key or Authorization: Bearer).",
            )
        if not principal.has_role(minimum_role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{minimum_role}' required (current role: '{principal.role}').",
            )
        return principal

    return Depends(_dep)


def get_org_quota_usage(engine: Engine, org_id: int) -> dict[str, int]:
    """Return current UTC-day run count, active job count, and org quota limits."""
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with session_scope(engine) as session:
        org = session.get(Organization, org_id)
        if org is None:
            raise LookupError(f"org_id {org_id} not found")
        runs_today = int(
            session.execute(
                select(func.count(Run.run_id)).where(
                    Run.org_id == org_id,
                    Run.created_at.like(f"{today_prefix}%"),
                )
            ).scalar_one()
        )
        active_jobs = int(
            session.execute(
                select(func.count(Run.run_id)).where(
                    Run.org_id == org_id,
                    Run.status.in_(("pending", "running")),
                )
            ).scalar_one()
        )
        return {
            "org_id": org.org_id,
            "runs_today": runs_today,
            "max_runs_per_day": org.max_runs_per_day,
            "active_jobs": active_jobs,
            "max_concurrent_jobs": org.max_concurrent_jobs,
            "remaining_today": max(0, org.max_runs_per_day - runs_today),
        }


def enforce_org_quota(engine: Engine, org_id: int) -> dict[str, int]:
    usage = get_org_quota_usage(engine, org_id)
    if usage["runs_today"] >= usage["max_runs_per_day"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Daily run quota exceeded ({usage['runs_today']}/{usage['max_runs_per_day']}).",
        )
    if usage["active_jobs"] >= usage["max_concurrent_jobs"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Concurrent job quota exceeded ({usage['active_jobs']}/{usage['max_concurrent_jobs']}).",
        )
    return usage

"""HMAC-SHA256 webhook signing, delivery, and audit logging."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request
from typing import Any

from sqlalchemy import Engine, select

from memory.engine import session_scope
from memory.models import Webhook, WebhookDelivery


def sign_payload(secret: str, payload_bytes: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()


def dispatch_webhook_event(
    engine: Engine,
    *,
    org_id: int | None,
    event_type: str,
    payload: dict[str, Any],
    run_id: int | None = None,
    timeout_s: float = 5.0,
) -> list[dict[str, Any]]:
    """Send HMAC-signed event to matching active webhooks and record deliveries."""
    if org_id is None:
        return []
    body_bytes = json.dumps({"event": event_type, "data": payload}, sort_keys=True).encode("utf-8")
    with session_scope(engine) as session:
        hooks = (
            session.execute(
                select(Webhook).where(Webhook.org_id == org_id, Webhook.active.is_(True))
            )
            .scalars()
            .all()
        )
        targets = [
            (h.webhook_id, h.url, h.signing_secret)
            for h in hooks
            if event_type in {e.strip() for e in h.events_csv.split(",")} or "*" in h.events_csv
        ]

    results: list[dict[str, Any]] = []
    for hook_id, url, secret in targets:
        sig = sign_payload(secret, body_bytes)
        status_code: int | None = None
        ok = False
        err: str | None = None
        if url.startswith(("http://", "https://")):
            req = urllib.request.Request(
                url,
                data=body_bytes,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "codesign-api/0.1",
                    "X-Codesign-Event": event_type,
                    "X-Codesign-Signature": f"sha256={sig}",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    status_code = int(resp.status)
                    ok = 200 <= status_code < 300
            except urllib.error.HTTPError as exc:
                status_code = int(exc.code)
                err = f"HTTP {exc.code}"
            except Exception as exc:
                err = str(exc)[:300]
        else:
            err = f"Unsupported webhook URL scheme: {url!r}"

        with session_scope(engine) as session:
            delivery = WebhookDelivery(
                webhook_id=hook_id,
                run_id=run_id,
                event_type=event_type,
                status_code=status_code,
                ok=ok,
                error=err,
                signature_sha256=sig,
            )
            session.add(delivery)
            session.flush()
            results.append(
                {
                    "delivery_id": delivery.delivery_id,
                    "webhook_id": hook_id,
                    "event_type": event_type,
                    "status_code": status_code,
                    "ok": ok,
                    "error": err,
                    "signature_sha256": sig,
                }
            )
    return results

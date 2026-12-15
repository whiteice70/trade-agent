"""Simulated local channel sink.

`sink_receipts` is an independent persistence table keyed by delivery_key and acts as the
"external" receiver. Four modes: success, explicit_fail, accept_then_timeout, no_receipt.
This is NOT a real email/messaging channel: every outbound message stays local.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..models import SinkReceipt
from ..utils import iso

SINK_MODES = {"success", "explicit_fail", "accept_then_timeout", "no_receipt"}


class SinkConflict(Exception):
    pass


class LocalSink:
    def __init__(self, clock):
        self.clock = clock

    def send(
        self,
        db: Session,
        *,
        delivery_key: str,
        tenant_id: str,
        payload_hash: str,
        payload: dict,
        mode: str,
        now: datetime | None = None,
    ) -> dict:
        """Deliver to the sink. Commits the sink receipt on the caller's session."""
        now = now or self.clock.now(db)
        if mode not in SINK_MODES:
            mode = "success"
        existing = db.get(SinkReceipt, delivery_key)
        if existing is not None:
            if existing.payload_hash != payload_hash:
                raise SinkConflict("delivery key reused with a different payload")
            return {
                "outcome": "duplicate",
                "receipt": {"delivery_key": existing.delivery_key, "status": existing.status,
                            "received_at": iso(existing.received_at), "mode": existing.mode},
            }
        if mode == "no_receipt":
            # Timeout with no recorded receipt: the receiver has no proof of delivery.
            return {"outcome": "timeout", "receipt": None}
        status = "failed" if mode == "explicit_fail" else "delivered"
        receipt = SinkReceipt(
            delivery_key=delivery_key,
            tenant_id=tenant_id,
            payload_hash=payload_hash,
            status=status,
            mode=mode,
            payload=payload,
            received_at=now,
            detail="explicit failure" if status == "failed" else "accepted",
        )
        db.add(receipt)
        db.flush()
        receipt_dict = {"delivery_key": delivery_key, "status": status, "received_at": iso(now), "mode": mode}
        if mode == "accept_then_timeout":
            # Receiver stored the message but the caller sees a timeout.
            return {"outcome": "timeout", "receipt": receipt_dict}
        if mode == "explicit_fail":
            return {"outcome": "failed", "receipt": receipt_dict}
        return {"outcome": "delivered", "receipt": receipt_dict}

    def query(self, db: Session, delivery_key: str) -> dict | None:
        r = db.get(SinkReceipt, delivery_key)
        if r is None:
            return None
        return {"delivery_key": r.delivery_key, "status": r.status, "received_at": iso(r.received_at),
                "mode": r.mode, "payload_hash": r.payload_hash}

    def count(self, db: Session, delivery_key: str | None = None) -> int:
        q = db.query(SinkReceipt)
        if delivery_key:
            q = q.filter(SinkReceipt.delivery_key == delivery_key)
        return q.count()

"""Idempotent demo dataset seeding."""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy.orm import Session

from .adapters.clock import DEMO_START
from .config import Settings
from .domain.quote_policy import validate_price_book
from .models import (
    ChannelAccount,
    DemoClock,
    KnowledgeDoc,
    Membership,
    Playbook,
    PriceBook,
    PriceTier,
    Product,
    Tenant,
    User,
)
from .utils import parse_iso


def _get_or_create(db: Session, model, defaults: dict | None = None, **filters):
    obj = db.query(model).filter_by(**filters).first()
    if obj is not None:
        return obj, False
    obj = model(**filters, **(defaults or {}))
    db.add(obj)
    db.flush()
    return obj, True


def seed_demo(ctx, dataset: str = "trade_demo") -> dict:
    """Seed the demo tenants, users, products, price books, knowledge and playbooks.

    Idempotent: existing records are never overwritten, the demo clock is not reset and
    operational data (conversations, quotes, audit) is untouched.
    """
    if dataset != "trade_demo":
        raise ValueError(f"unknown dataset: {dataset}")
    base = Path(ctx.settings.base_dir)
    data = json.loads((base / "fixtures" / "trade_demo.json").read_text(encoding="utf-8"))
    created = {"tenants": 0, "users": 0, "memberships": 0, "channel_accounts": 0, "products": 0,
               "price_books": 0, "knowledge": 0, "playbooks": 0}
    with ctx.db.tx() as db:
        for t in data["tenants"]:
            tenant, was_created = _get_or_create(db, Tenant, {"name": t["name"]}, slug=t["slug"])
            created["tenants"] += int(was_created)
            for m in t["members"]:
                user, u_created = _get_or_create(
                    db, User, {"name": m["name"], "email": m["email"], "is_demo": True}, alias=m["alias"]
                )
                created["users"] += int(u_created)
                member, m_created = _get_or_create(
                    db, Membership,
                    {"role": m["role"], "team": m.get("team"), "enabled": True,
                     "can_confirm_stock": bool(m.get("can_confirm_stock"))},
                    tenant_id=tenant.id, user_id=user.id,
                )
                created["memberships"] += int(m_created)
            for acct in t["channel_accounts"]:
                _, c_created = _get_or_create(
                    db, ChannelAccount, {"tenant_id": tenant.id, "channel": "simulated_mail", "active": True},
                    account_key=acct,
                )
                created["channel_accounts"] += int(c_created)
            for p in t["products"]:
                _, p_created = _get_or_create(
                    db, Product,
                    {"name": p["name"], "description": p.get("description"), "spec": p.get("spec", {}),
                     "packaging": p.get("packaging", {}), "moq": p.get("moq", 100), "unit": p.get("unit", "pcs"),
                     "currency": p.get("currency", "USD")},
                    tenant_id=tenant.id, sku=p["sku"],
                )
                created["products"] += int(p_created)
            for pb in t["price_books"]:
                existing = db.query(PriceBook).filter_by(tenant_id=tenant.id, sku=pb["sku"], version=pb["version"]).first()
                if existing is None:
                    book = PriceBook(
                        tenant_id=tenant.id, sku=pb["sku"], version=pb["version"], currency=pb.get("currency", "USD"),
                        incoterm=pb.get("incoterm", "FOB"), incoterm_place=pb.get("incoterm_place", "Ningbo"),
                        validity_days=int(pb.get("validity_days", 7)),
                        effective_from=parse_iso(pb["effective_from"]),
                        effective_to=parse_iso(pb["effective_to"]) if pb.get("effective_to") else None,
                        status="ACTIVE",
                    )
                    tiers = [{"min_qty": a, "max_qty": b, "unit_price_minor": c} for a, b, c in pb["tiers"]]
                    # validate policy at release: ranges must be gapless, non-overlapping and effective
                    errors = validate_price_book(
                        {"status": "ACTIVE", "effective_from": book.effective_from, "effective_to": book.effective_to,
                         "moq": p.get("moq", 100)}, tiers, DEMO_START,
                    )
                    if errors:
                        raise ValueError(f"invalid seeded price book {book.version}: {errors}")
                    db.add(book)
                    db.flush()
                    for tr in tiers:
                        db.add(PriceTier(tenant_id=tenant.id, price_book_id=book.id, **tr))
                    created["price_books"] += 1
            for k in t.get("knowledge", []):
                _, k_created = _get_or_create(
                    db, KnowledgeDoc,
                    {"title": k["title"], "body": k["body"], "sku": k.get("sku"), "language": k.get("language", "en"),
                     "disclosure_level": k.get("disclosure_level", "public"), "status": k.get("status", "PUBLISHED"),
                     "version": 1, "reviewer": "seed", "effective_from": parse_iso(k["effective_from"]) if k.get("effective_from") else None,
                     "effective_to": parse_iso(k["effective_to"]) if k.get("effective_to") else None,
                     "source": k.get("source"), "kind": k.get("kind", "general")},
                    tenant_id=tenant.id, doc_key=k["doc_key"],
                )
                created["knowledge"] += int(k_created)
            for pb in t.get("playbooks", []):
                existing = db.query(Playbook).filter_by(tenant_id=tenant.id, title=pb["title"]).first()
                if existing is None:
                    db.add(Playbook(
                        tenant_id=tenant.id, title=pb["title"], scenario=pb["scenario"], stage=pb.get("stage"),
                        suggested_reply=pb["suggested_reply"], prohibited=pb.get("prohibited"),
                        evidence=pb.get("evidence"), language=pb.get("language", "zh"), status="PUBLISHED",
                        version=1, reviewer="seed",
                    ))
                    created["playbooks"] += 1
        clock = db.get(DemoClock, 1)
        if clock is None:
            db.add(DemoClock(id=1, now=DEMO_START))
    return {"dataset": dataset, "created": created}


def reset_operational_tables(ctx) -> None:
    """Delete operational rows but keep seed data. Only for isolated demo databases."""
    from . import models

    if not ctx.settings.is_demo:
        raise RuntimeError("reset is only allowed in demo/test environments")
    tables = [
        models.AuditEvent, models.Usage, models.Run, models.Decision, models.Feedback, models.Outbox, models.SinkReceipt,
        models.Draft, models.Approval, models.Handoff, models.Job, models.Confirmation, models.Quote, models.PriceTier.__table__,
    ]
    # keep price tiers; delete in FK-safe order
    tables = [
        models.Feedback, models.Approval, models.Outbox, models.SinkReceipt, models.Draft, models.Confirmation,
        models.Quote, models.Handoff, models.Job, models.Decision, models.Usage, models.Run, models.AuditEvent,
        models.Notice, models.FieldEvidence, models.Requirement, models.Message, models.Conversation, models.Contact,
        models.AuthSession, models.IdempotencyKey, models.ModelBudget, models.BudgetReservation, models.Kv,
        models.WorkerHeartbeat,
    ]
    with ctx.db.tx() as db:
        for model in tables:
            db.query(model).delete()
        db.query(DemoClock).update({DemoClock.now: DEMO_START})

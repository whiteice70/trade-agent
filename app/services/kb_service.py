"""Knowledge documents and sales playbooks: create (draft), publish (manager), withdraw/rollback."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..errors import AppError, ForbiddenError, PreconditionError, StaleVersionError
from ..models import KnowledgeDoc, Playbook
from ..utils import iso, parse_iso
from .audit import audit


def _next_doc_key(db: Session, tenant_id: str) -> str:
    rows = db.query(KnowledgeDoc).filter(KnowledgeDoc.tenant_id == tenant_id).all()
    mx = 0
    for r in rows:
        if r.doc_key and r.doc_key.upper().startswith("K"):
            try:
                mx = max(mx, int(r.doc_key[1:]))
            except ValueError:
                pass
    return f"K{mx + 1}"


def create_knowledge_doc(ctx, db: Session, membership, data: dict, trace_id: str | None = None) -> KnowledgeDoc:
    if membership.role not in ("knowledge_editor", "manager"):
        raise ForbiddenError("只有知识编辑或销售经理可以创建知识草稿。", code="KNOWLEDGE_EDITOR_REQUIRED")
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    if not title or not body:
        raise AppError("title 和 body 不能为空", code="INVALID_KNOWLEDGE", status=400)
    if len(body) > 20000:
        raise AppError("知识正文超过大小上限", code="KNOWLEDGE_TOO_LARGE", status=400)
    if data.get("language") and data["language"] not in ("zh", "en", "de", "fr", "es"):
        raise AppError("unsupported language", code="INVALID_LANGUAGE", status=400)
    doc_key = (data.get("doc_key") or "").strip() or _next_doc_key(db, membership.tenant_id)
    disclosure = data.get("disclosure_level") or "public"
    if disclosure not in ("public", "internal"):
        raise AppError("disclosure_level must be public or internal", code="INVALID_DISCLOSURE", status=400)
    same = db.query(KnowledgeDoc).filter(KnowledgeDoc.tenant_id == membership.tenant_id,
                                         KnowledgeDoc.doc_key == doc_key).all()
    version = max([d.version for d in same], default=0) + 1
    now = ctx.clock.now(db)
    try:
        ef = parse_iso(data["effective_from"]) if data.get("effective_from") else now
        et = parse_iso(data["effective_to"]) if data.get("effective_to") else None
    except Exception:
        raise AppError("effective_from/effective_to must be ISO 8601", code="INVALID_EFFECTIVE_WINDOW", status=400)
    if et is not None and et <= ef:
        raise AppError("effective_to must be after effective_from", code="INVALID_EFFECTIVE_WINDOW", status=400)
    doc = KnowledgeDoc(
        tenant_id=membership.tenant_id, doc_key=doc_key, title=title, body=body, sku=data.get("sku"),
        language=data.get("language") or "en", disclosure_level=disclosure, status="DRAFT", version=version,
        effective_from=ef, effective_to=et, source=data.get("source") or "manual", kind=data.get("kind") or "general",
        created_by=membership.user_id,
    )
    db.add(doc)
    db.flush()
    audit(db, membership.tenant_id, membership.user_id, "knowledge.created", "knowledge_doc", doc.id,
          after={"doc_key": doc_key, "version": version, "status": "DRAFT", "disclosure_level": disclosure},
          trace_id=trace_id)
    return doc


def publish_knowledge_doc(ctx, db: Session, doc: KnowledgeDoc, membership, note: str | None,
                          expected_version: int | None, trace_id: str | None = None) -> KnowledgeDoc:
    if membership.role != "manager":
        raise ForbiddenError("只有销售经理可以审核发布知识文档。", code="MANAGER_REQUIRED")
    if expected_version is not None and expected_version != doc.version:
        raise StaleVersionError("知识文档版本已变化，请刷新后重试。")
    if doc.status == "PUBLISHED":
        raise PreconditionError("该文档已是发布状态。", code="KNOWLEDGE_ALREADY_PUBLISHED")
    now = ctx.clock.now(db)
    older = db.query(KnowledgeDoc).filter(KnowledgeDoc.tenant_id == doc.tenant_id, KnowledgeDoc.doc_key == doc.doc_key,
                                          KnowledgeDoc.id != doc.id, KnowledgeDoc.status == "PUBLISHED").all()
    for o in older:
        o.status = "RETIRED"
    doc.status = "PUBLISHED"
    doc.reviewer = membership.user_id
    doc.review_note = note
    if doc.effective_from is None:
        doc.effective_from = now
    audit(db, doc.tenant_id, membership.user_id, "knowledge.published", "knowledge_doc", doc.id, reason=note,
          before={"status": "DRAFT/ RETIRED"}, after={"status": "PUBLISHED", "version": doc.version,
                                                      "retired_previous": [o.id for o in older]}, trace_id=trace_id)
    # index the newly published version for hybrid retrieval (chunks keep doc_id/version; withdrawn docs are filtered
    # at read time and are never returned once their KnowledgeDoc status changes)
    from ..integrations.retrieval import index_document, mark_document_retired

    for o in older:
        mark_document_retired(db, o)
    index_document(ctx, db, doc)
    db.flush()
    return doc


def retire_knowledge_doc(ctx, db: Session, doc: KnowledgeDoc, membership, note: str | None,
                         trace_id: str | None = None) -> KnowledgeDoc:
    if membership.role != "manager":
        raise ForbiddenError("只有销售经理可以撤回知识文档。", code="MANAGER_REQUIRED")
    doc.status = "RETIRED"
    doc.reviewer = membership.user_id
    doc.review_note = note
    audit(db, doc.tenant_id, membership.user_id, "knowledge.retired", "knowledge_doc", doc.id, reason=note,
          after={"status": "RETIRED"}, trace_id=trace_id)
    from ..integrations.retrieval import mark_document_retired

    mark_document_retired(db, doc)
    db.flush()
    return doc


def create_playbook(ctx, db: Session, membership, data: dict, trace_id: str | None = None) -> Playbook:
    if membership.role not in ("salesperson", "knowledge_editor", "manager"):
        raise ForbiddenError("当前身份不能提交经验草稿。", code="PLAYBOOK_SUBMIT_FORBIDDEN")
    title = (data.get("title") or "").strip()
    scenario = (data.get("scenario") or "").strip()
    reply_text = (data.get("suggested_reply") or "").strip()
    if not title or not scenario or not reply_text:
        raise AppError("title、scenario、suggested_reply 必填", code="INVALID_PLAYBOOK", status=400)
    # de-identified: strip anything that looks like an email or phone number
    import re

    def redact(v):
        if not v:
            return v
        v = str(v)
        v = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", v)
        v = re.sub(r"\+?\d[\d\s-]{7,}\d", "[phone]", v)
        return v

    reply_text = redact(reply_text)
    scenario = redact(scenario)
    prohibited = redact(data.get("prohibited"))
    evidence = redact(data.get("evidence"))
    rows = db.query(Playbook).filter(Playbook.tenant_id == membership.tenant_id, Playbook.title == title).all()
    version = max([p.version for p in rows], default=0) + 1
    pb = Playbook(
        tenant_id=membership.tenant_id, title=title, scenario=scenario, stage=data.get("stage"),
        suggested_reply=reply_text, prohibited=prohibited, evidence=evidence,
        language=data.get("language") or "zh", status="DRAFT", version=version, submitted_by=membership.user_id,
    )
    db.add(pb)
    db.flush()
    audit(db, membership.tenant_id, membership.user_id, "playbook.created", "playbook", pb.id,
          after={"title": title, "version": version, "status": "DRAFT"}, trace_id=trace_id)
    return pb


def publish_playbook(ctx, db: Session, pb: Playbook, membership, note: str | None, expected_version: int | None,
                     trace_id: str | None = None) -> Playbook:
    if membership.role != "manager":
        raise ForbiddenError("只有销售经理可以审核发布经验。", code="MANAGER_REQUIRED")
    if expected_version is not None and expected_version != pb.version:
        raise StaleVersionError("经验版本已变化，请刷新后重试。")
    if pb.status == "PUBLISHED":
        raise PreconditionError("该经验已是发布状态。", code="PLAYBOOK_ALREADY_PUBLISHED")
    older = db.query(Playbook).filter(Playbook.tenant_id == pb.tenant_id, Playbook.title == pb.title,
                                      Playbook.id != pb.id, Playbook.status == "PUBLISHED").all()
    for o in older:
        o.status = "RETIRED"
    pb.status = "PUBLISHED"
    pb.reviewer = membership.user_id
    pb.review_note = note
    audit(db, pb.tenant_id, membership.user_id, "playbook.published", "playbook", pb.id, reason=note,
          before={"status": "DRAFT/RETIRED"}, after={"status": "PUBLISHED", "version": pb.version,
                                                      "retired_previous": [o.id for o in older]}, trace_id=trace_id)
    db.flush()
    return pb


def withdraw_playbook(ctx, db: Session, pb: Playbook, membership, note: str | None,
                      trace_id: str | None = None) -> Playbook:
    if membership.role != "manager":
        raise ForbiddenError("只有销售经理可以撤回经验。", code="MANAGER_REQUIRED")
    pb.status = "RETIRED"
    pb.reviewer = membership.user_id
    pb.review_note = note
    audit(db, pb.tenant_id, membership.user_id, "playbook.retired", "playbook", pb.id, reason=note,
          after={"status": "RETIRED"}, trace_id=trace_id)
    db.flush()
    return pb

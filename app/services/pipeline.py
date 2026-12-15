"""Per-turn agent pipeline: snapshot -> extract (no tx) -> merge -> decide -> persist (tx2)."""
from __future__ import annotations

import copy
from datetime import timedelta

from sqlalchemy.orm import Session

from ..domain.quote_policy import evaluate_quote
from ..domain.requirements import (
    apply_changes,
    clarification_fields,
    compute_missing,
    compute_score,
    fingerprint_of,
    normalize_fields,
)
from ..models import (
    Confirmation,
    Contact,
    Conversation,
    Decision,
    Draft,
    FieldEvidence,
    Handoff,
    Job,
    Message,
    Notice,
    Quote,
    Requirement,
)
from ..utils import iso, jhash
from .audit import audit
from .common import (
    ACTIVE_QUOTE_STATUSES,
    active_handoff,
    add_notice,
    build_quote_ctx,
    load_active_evidence,
    next_order_no,
    supersede_quotes_for_conversation,
)
from .extraction import ExtractionOutcome, run_extraction
from .jobs import enqueue_job, mark_job_done

BLOCKER_LABELS = {
    "MISSING_FIELDS": "采购字段缺失",
    "QUANTITY_AMBIGUOUS": "数量存在多个候选，需澄清",
    "QUANTITY_UNCERTAIN": "数量表达不确定，需确认",
    "COUNTRY_AMBIGUOUS": "目的国存在歧义，需澄清",
    "LOCK_CONFLICT": "人工锁定字段被客户修改，需核对",
    "LATE_MESSAGE_CONFLICT": "迟到旧消息与较新确认值矛盾，需人工核对",
    "MULTI_SKU": "询价包含多个商品，需人工拆分",
    "PRODUCT_NOT_UNIQUE": "商品未匹配到唯一在售 SKU",
    "CUSTOM_PACKAGING": "定制包装需人工核实",
    "BELOW_MOQ": "数量低于最低起订量（MOQ 100）",
    "NOT_FULL_CARTON": "标准盒装须整箱（20 只/箱），禁止自动凑整",
    "TERMS_NOT_SUPPORTED": "客户要求的贸易条款不支持（仅支持 FOB Ningbo）",
    "PRICE_BOOK_EXPIRED": "当前没有生效的价格表",
    "PRICE_BOOK_INVALID": "价格表区间配置无效",
    "PRICE_TIER_MISSING": "当前数量没有匹配价格档位",
    "DISCOUNT_EXCEEDED": "折扣超过 5% 上限，必须拒绝",
    "DISCOUNT_PENDING": "折扣待经理审批",
    "DATE_AMBIGUOUS": "客户日期表达需确认指发货还是送达",
    "DELIVERY_PENDING": "交期待负责人核实并附证据确认",
    "STOCK_UNVERIFIED": "库存未核实，不得对外承诺",
}

COUNTRY_ZH = {
    "DE": "德国", "FR": "法国", "GB": "英国", "US": "美国", "IT": "意大利", "ES": "西班牙", "NL": "荷兰",
    "PL": "波兰", "CA": "加拿大", "AU": "澳大利亚", "JP": "日本", "KR": "韩国", "BR": "巴西", "MX": "墨西哥",
    "IN": "印度", "AE": "阿联酋", "SE": "瑞典", "BE": "比利时", "AT": "奥地利", "CH": "瑞士", "DK": "丹麦",
    "NO": "挪威", "FI": "芬兰", "PT": "葡萄牙", "TR": "土耳其", "SA": "沙特", "SG": "新加坡", "MY": "马来西亚",
    "VN": "越南", "TH": "泰国", "ID": "印尼", "PH": "菲律宾", "NZ": "新西兰", "ZA": "南非", "RU": "俄罗斯",
    "CZ": "捷克", "GR": "希腊",
}

SUGGESTIONS = {
    "create_quote": ["核对条款与报价预览，创建报价候选并提交审批", "尚未确认现货或交期，发送前不得作交付承诺"],
    "request_confirmation": ["折扣需由经理审批，批准前只可内部试算", "核对确认凭据适用范围后再签发报价"],
    "ask_date_meaning": ["向客户确认为周五发货还是送达，并保留原始日期表达", "交期与库存由负责人核实后录入确认凭据"],
    "verify_stock_delivery": ["由有权限的负责人核实库存与交期并附来源证据", "确认时长与数量绑定后再提交审批"],
    "reject_discount_request": ["折扣超过 5% 上限，必须拒绝该方案，不可拆分规避", "由经理说明拒绝理由并记录审计"],
    "review_trade_terms": ["仅可提供 FOB Ningbo，不得虚构运费或套用其他条款"],
    "revise_quantity": ["与客户确认调整到 MOQ 及整箱数量，禁止自动凑整"],
    "review_custom_packaging": ["核实印刷、定制起订量与成本后再报价"],
    "manual_split_inquiry": ["询价包含多个商品/型号：请逐项保留原文并人工拆分，不要自动报总价"],
    "clarify_requirement": ["先向客户澄清歧义字段，暂不可签发报价"],
    "review_lock_conflict": ["人工锁定字段被客户修改：核对证据后选择保留人工值或解锁更正"],
    "review_late_message": ["收到发生时间更早的迟到消息且与较新确认值矛盾：已保留较新值并标注待核对，请人工确认客户真实意图"],
    "manual_new_opportunity": ["客户已关闭的商机出现新需求，请确认是否新建商机并关联历史"],
    "human_after_sales": ["售后事项已转人工：核对订单与问题证据，不要进入营销或自动报价"],
    "verify_knowledge": ["知识库无已发布依据或存在冲突：请人工核实后回复，不要编造答案"],
    "review_quote_preview": ["核对报价预览与条款后创建报价候选"],
}


def _clarification_text(fields: dict, clarify: list[str], language: str, contact_name: str | None) -> str:
    f = normalize_fields(fields)
    known_qty = f.get("quantity")
    if language == "zh":
        prefix = "感谢您的询价。"
        if f.get("sku") and known_qty:
            prefix = f"感谢您关于 {known_qty} 只{f.get('color') == 'black' and '黑色' or (f.get('color') == 'white' and '白色' or '')}{f.get('capacity_ml') or ''} mL {f.get('sku')} 的询价。"
        parts = {
            "packaging": "您需要标准独立盒还是定制包装？",
            "destination_country": "请告知目的国，以便我们按正确条款报价。",
            "color": "您希望黑色还是白色？",
            "capacity_ml": "您需要多大容量（例如 500 mL）？",
            "quantity": "请问需要多少只？",
            "sku": "请问您感兴趣的产品型号是哪一款？",
        }
        body = "".join(parts.get(k, "") for k in clarify[:2])
        return prefix + body
    prefix = "Thanks for your inquiry."
    if f.get("sku") and known_qty:
        color = f.get("color") or ""
        cap = f.get("capacity_ml")
        prefix = (f"Thanks for your inquiry about {known_qty} {color} {cap} mL bottles." if color and cap
                  else f"Thanks for your inquiry about {known_qty} pieces of {f.get('sku')}.")
    parts = {
        "packaging": "Would you like our standard individual boxes or custom packaging?",
        "destination_country": "Which country should we quote for?",
        "color": "Which color would you prefer, black or white?",
        "capacity_ml": "Which capacity do you need, for example 500 mL?",
        "quantity": "How many pieces would you like to quote for?",
        "sku": "Which product model are you interested in?",
    }
    if "quantity" in clarify and f.get("quantity_candidates"):
        vals = f["quantity_candidates"]
        num = " or ".join(f"{v:,}" for v in vals)
        body = f"Would you like {num} pcs?" + "".join(parts.get(k, "") for k in clarify if k != "quantity")
    else:
        body = " ".join(parts.get(k, "") for k in clarify[:2]).strip()
    return (prefix + " " + body).strip()


def _knowledge_answer_text(doc: dict, language: str) -> str:
    if language == "zh":
        return f"感谢您的咨询。关于 {doc.get('sku') or '该产品'}：{doc['body']}\n\n如需正式报价，请告知采购数量、包装方式与目的国。"
    return (f"Thanks for your question. About {doc.get('sku') or 'this product'}: {doc['body']}\n\n"
            f"If you would like a formal quotation, please let us know the quantity, packaging and destination country.")


def _build_summary(db: Session, conv: Conversation, contact: Contact, fields: dict, signals: dict,
                   preview: dict, now, intent: str, knowledge_refs: list[dict] | None = None) -> str:
    f = normalize_fields(fields)
    country = COUNTRY_ZH.get(f.get("destination_country"), f.get("destination_country") or "目的国待确认")
    color_zh = {"black": "黑色", "white": "白色"}.get(f.get("color"), "")
    qty = f.get("quantity")
    sku = f.get("sku") or "商品待确认"
    head = f"{country}买家，"
    if qty:
        head += f"{qty} 只{color_zh}{f.get('capacity_ml') or ''} mL {sku}，"
    else:
        head += f"{sku}，"
    pk = {"standard_box": "标准独立盒", "custom": "定制包装"}.get(f.get("packaging"), "包装待确认")
    if preview.get("cartons"):
        pk += f"，共 {preview['cartons']} 箱"
    head += pk + "。"
    sig_txt = ""
    if signals.get("formal_quote", {}).get("value"):
        sig_txt = "客户明确要求正式报价。"
    totals = preview.get("totals")
    amount_txt = ""
    if totals:
        from ..utils import money_display

        cur = preview.get("currency", "USD")
        if totals.get("discount_bps"):
            amount_txt = (f"{preview.get('policy_version')} 算得原价 {money_display(totals['subtotal_minor'], cur)}，"
                          f"折后 {money_display(totals['total_minor'], cur)}（仅内部试算），条件 {preview.get('incoterm')} {preview.get('incoterm_place')}。")
        else:
            amount_txt = (f"{preview.get('policy_version')} 算得 {money_display(totals['total_minor'], cur)}，"
                          f"条件 {preview.get('incoterm')} {preview.get('incoterm_place')}。")
    pending_txt = ""
    blockers = preview.get("blockers") or []
    if blockers:
        labels = [BLOCKER_LABELS.get(b, b) for b in blockers if b != "MISSING_FIELDS"]
        if labels:
            pending_txt = "待确认：" + "、".join(labels[:5]) + "。"
    if not preview.get("blockers") and totals:
        pending_txt = "尚未确认现货或交期。"
    sugg = SUGGESTIONS.get(preview.get("next_action", ""), [])
    sugg_txt = ("建议：" + "；".join(sugg) + "。") if sugg else ""
    if signals.get("customer_claims_approval", {}).get("value"):
        pending_txt += "客户声称折扣已获批，仅为客户陈述，需企业侧审批记录。"
    # evidence refs from latest evidence rows
    ev_rows = (
        db.query(FieldEvidence)
        .filter(FieldEvidence.conversation_id == conv.id, FieldEvidence.revision > 0)
        .all()
    )
    refs: list[str] = []
    msg_ids = {r.message_id for r in ev_rows if r.message_id}
    if msg_ids:
        msgs = db.query(Message).filter(Message.id.in_(tuple(msg_ids))).order_by(Message.seq).all()
        refs = [f"M{m.seq}" for m in msgs if m.direction == "inbound"]
    ref_txt = f"证据来自 {'、'.join(dict.fromkeys(refs))}。" if refs else ""
    return head + sig_txt + amount_txt + pending_txt + sugg_txt + ref_txt


def _pending_items(preview: dict, merged_fields: dict, signals: dict, conflicts: list[dict], extra: list[dict] | None = None) -> list[dict]:
    items = [{"code": b, "label": BLOCKER_LABELS.get(b, b)} for b in preview.get("blockers", []) if b != "MISSING_FIELDS"]
    if conflicts:
        for c in conflicts:
            if c.get("type") == "manual_lock":
                items.append({"code": "LOCK_CONFLICT", "label": f"字段 {c.get('field')} 被人工锁定为 {c.get('existing')}，客户提出 {c.get('incoming')}"})
            if c.get("type") == "late_message":
                items.append({"code": "LATE_MESSAGE_CONFLICT", "label": f"迟到旧消息称 {c.get('field')}={c.get('incoming')}，与较新确认值 {c.get('existing')} 矛盾，已保留较新值待核对"})
    if signals.get("customer_claims_approval", {}).get("value"):
        items.append({"code": "CUSTOMER_CLAIM_UNVERIFIED", "label": "客户声称折扣已获批，仅为客户陈述，等待有权人员审批"})
    for e in extra or []:
        items.append(e)
    seen = set()
    out = []
    for it in items:
        key = (it["code"], it["label"])
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


def _evidence_entries(db: Session, conv_id: str, batch: list[dict], validated: dict) -> list[dict]:
    """All customer messages so far (with extracted spans) become handoff evidence."""
    out = []
    spans_by_msg: dict[str, list] = {}
    for ch in validated.get("changes", []):
        spans_by_msg.setdefault(ch.get("message_id") or "", []).append({"field": ch["field"], "span": ch["span"]})
    msgs = (db.query(Message).filter(Message.conversation_id == conv_id, Message.direction == "inbound")
            .order_by(Message.seq).all())
    for m in msgs:
        out.append({
            "message_id": m.id,
            "ref": f"M{m.seq}",
            "excerpt": (m.body or "")[:160],
            "spans": spans_by_msg.get(m.id, []),
        })
    return out


def _assign_owner(db: Session, tenant_id: str, conv: Conversation) -> str | None:
    if conv.owner_id:
        return conv.owner_id
    from ..models import Membership

    m = (
        db.query(Membership)
        .filter(Membership.tenant_id == tenant_id, Membership.role == "salesperson", Membership.enabled == True)  # noqa: E712
        .order_by(Membership.created_at, Membership.id)
        .first()
    )
    return m.user_id if m else None


def _upsert_handoff(db: Session, conv: Conversation, *, reasons: list[str], priority: str, summary: str,
                    evidence: list[dict], pending: list[dict], suggestions: list[str], now) -> tuple[Handoff, bool]:
    ho = active_handoff(db, conv.tenant_id, conv.id)
    created = False
    if ho is None:
        owner = _assign_owner(db, conv.tenant_id, conv)
        if conv.owner_id is None and owner is not None:
            conv.owner_id = owner
        ho = Handoff(
            tenant_id=conv.tenant_id,
            conversation_id=conv.id,
            owner_id=owner,
            status="OPEN",
            priority=priority,
            reasons=list(dict.fromkeys(reasons)),
            summary=summary,
            evidence=list(evidence),
            pending=list(pending),
            suggestions=list(suggestions),
            due_at=now + timedelta(minutes=30),
        )
        db.add(ho)
        db.flush()
        created = True
    else:
        ho.reasons = list(dict.fromkeys(list(ho.reasons or []) + reasons))
        if priority == "high":
            ho.priority = "high"
        ho.summary = summary
        existing_ids = {e.get("message_id") for e in (ho.evidence or [])}
        merged_ev = list(ho.evidence or [])
        for e in evidence:
            if e.get("message_id") not in existing_ids:
                merged_ev.append(e)
        ho.evidence = merged_ev
        ho.pending = pending
        ho.suggestions = suggestions
        ho.version = (ho.version or 1) + 1
        db.flush()
    return ho, created


def process_extraction_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    """Process a PROCESS_MESSAGE or REEVALUATE job. Returns summary dict."""
    conversation_id = job["conversation_id"]
    tenant_id = job["tenant_id"]
    is_reeval = job["kind"] == "REEVALUATE"

    for recompute in range(3):
        # ---------------- 1) snapshot read (no write tx held during model call)
        s = ctx.db.session()
        try:
            conv = s.get(Conversation, conversation_id)
            if conv is None:
                raise RuntimeError(f"conversation {conversation_id} not found")
            snapshot_version = conv.version
            snapshot_applied = conv.applied_through_seq
            contact = s.get(Contact, conv.contact_id)
            cur_rev = s.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
            fields = normalize_fields(cur_rev.fields if cur_rev else None)
            signals = copy.deepcopy(cur_rev.signals) if cur_rev and cur_rev.signals else {}
            conflicts = copy.deepcopy(cur_rev.conflicts) if cur_rev and cur_rev.conflicts else []
            revision_no = cur_rev.revision if cur_rev else 0
            prev_fingerprint = cur_rev.fingerprint if cur_rev else None
            active_evidence, _ = load_active_evidence(s, conv.id)
            active_quote = s.get(Quote, conv.active_quote_id) if conv.active_quote_id else None
            has_active_quote = bool(active_quote and active_quote.status in ACTIVE_QUOTE_STATUSES)
            if is_reeval:
                msgs = []
            else:
                msgs = (
                    s.query(Message)
                    .filter(Message.conversation_id == conv.id, Message.direction == "inbound",
                            Message.seq > snapshot_applied)
                    .order_by(Message.seq)
                    .all()
                )
                if not msgs:
                    return {"result": "no_new_messages", "conversation_id": conv.id}
            batch = [{"ref": f"M{m.seq}", "id": m.id, "seq": m.seq, "body": m.body, "occurred_at": iso(m.occurred_at)} for m in msgs]
            batch_map = {b["ref"]: {"id": b["id"], "body": b["body"], "direction": "inbound",
                                     "occurred_at": b["occurred_at"]} for b in batch}
            last_body = batch[-1]["body"] if batch else ""
            last_msg_id = batch[-1]["id"] if batch else None
            last_seq = batch[-1]["seq"] if batch else snapshot_applied
            extract_context = {
                "fields": fields,
                "signals": {k: (v.get("value") if isinstance(v, dict) else v) for k, v in signals.items()},
                "conflicts": conflicts,
                "missing": compute_missing(fields),
                "has_active_quote": has_active_quote,
                "language": (contact.language if contact else "en") or "en",
                "case_id": job.get("payload", {}).get("case_id"),
                "replay_key": job.get("payload", {}).get("replay_key"),
            }
            contact_lang = (contact.language if contact else "en") or "en"
            contact_name = contact.name if contact else None
            do_not_contact = bool(contact.do_not_contact) if contact else False
        finally:
            s.close()

        # ---------------- 2) extraction outside any DB transaction
        if is_reeval:
            validated = {
                "ok": True, "changes": [], "signals": [], "risks": [], "rejected": [], "intent": "reevaluate",
                "language": contact_lang, "suggested_action": "none", "clarification_fields": [],
            }
            outcome = ExtractionOutcome(validated=validated, requested_mode="rules", used_mode="rules",
                                        model_name="reevaluate", degraded=False, calls=0, cost_source="no_external_call",
                                        cost_micros=0)
        else:
            outcome = run_extraction(ctx, tenant_id=tenant_id, conversation_id=conversation_id,
                                     job_id=job["id"], trace_id=trace_id, context=extract_context, batch=batch)
            validated = outcome.validated

        # ---------------- 3) write transaction with optimistic concurrency re-check
        stale = False
        result_summary: dict = {}
        try:
            with ctx.db.tx() as db:
                conv = db.get(Conversation, conversation_id)
                if conv.version != snapshot_version or conv.applied_through_seq != snapshot_applied:
                    stale = True
                else:
                    result_summary = _apply_and_persist(
                        ctx, db, job, conv, contact, batch, batch_map, validated, outcome,
                        fields, signals, conflicts, active_evidence, revision_no, prev_fingerprint,
                        has_active_quote, active_quote, last_body, last_msg_id, last_seq, is_reeval, trace_id,
                    )
        except Exception:
            raise
        if stale:
            continue
        return result_summary
    raise RuntimeError("conversation kept changing; exceeded recompute attempts")


def _apply_and_persist(ctx, db: Session, job: dict, conv: Conversation, contact: Contact | None, batch: list[dict],
                       batch_map: dict, validated: dict, outcome: ExtractionOutcome, fields: dict, signals: dict,
                       conflicts: list[dict], active_evidence: dict, revision_no: int, prev_fingerprint: str | None,
                       has_active_quote: bool, active_quote: Quote | None, last_body: str, last_msg_id: str | None,
                       last_seq: int, is_reeval: bool, trace_id: str | None) -> dict:
    from ..agent.tools import ToolRunner

    tool_runner = ToolRunner(max_calls=ctx.settings.max_tool_calls_per_turn, max_same_error=2)
    tool_failed = False
    tenant_id = conv.tenant_id
    now = ctx.clock.now(db)
    now_iso = iso(now)
    contact_lang = (contact.language if contact else "en") or "en"
    contact_name = contact.name if contact else None
    do_not_contact = bool(contact.do_not_contact) if contact else False
    old_fields = normalize_fields(fields)

    if is_reeval:
        merged_fields = normalize_fields(copy.deepcopy(fields))
        merged_signals = copy.deepcopy(signals or {})
        merged_conflicts = copy.deepcopy(conflicts or [])
        evidence_events = []
        lock_conflicts = []
        has_late_conflict_merge = False
    else:
        merge = apply_changes(fields, signals, conflicts, active_evidence, validated["changes"], validated["signals"],
                              batch_map, now_iso)
        merged_fields, merged_signals, merged_conflicts = merge.fields, merge.signals, merge.conflicts
        evidence_events = merge.evidence_events
        lock_conflicts = merge.lock_conflicts
        has_late_conflict_merge = bool(getattr(merge, "late_conflicts", None))

    # turn-level multi-SKU risk is persisted as a conflict so preview/detail keep blocking consistently
    turn_signal_kinds = {x["kind"] for x in (validated.get("signals") or []) if x.get("value", True)}
    if "multi_sku" in turn_signal_kinds and not any(c.get("type") == "multi_sku" for c in merged_conflicts):
        merged_conflicts.append({"type": "multi_sku", "field": "sku", "message_id": last_msg_id,
                                 "detail": "询价包含多个商品/型号，需人工拆分处理"})
    if any(r.get("kind") == "country_ambiguous" for r in (validated.get("risks") or [])) and not any(
        c.get("type") == "country_ambiguous" for c in merged_conflicts
    ):
        merged_conflicts.append({"type": "country_ambiguous", "field": "destination_country",
                                 "message_id": last_msg_id, "detail": "国家名存在歧义（如 Georgia），需向客户确认"})
    new_fp = fingerprint_of(merged_fields, merged_signals, merged_conflicts)
    quote_fields_changed = [k for k in (
        "sku", "capacity_ml", "color", "quantity", "quantity_candidates", "packaging", "destination_country",
        "requested_incoterm", "requested_incoterm_place", "requested_date_text", "discount_requested_bps", "cartons",
    ) if old_fields.get(k) != merged_fields.get(k)]
    key_fields_changed = bool(quote_fields_changed)
    confirm_affecting = any(k in ("sku", "quantity", "packaging", "destination_country", "discount_requested_bps",
                                  "requested_date_text", "requested_incoterm") for k in quote_fields_changed)

    # ---- revision
    if revision_no == 0 or new_fp != prev_fingerprint:
        rev_no = revision_no + 1
        req = Requirement(
            tenant_id=tenant_id, conversation_id=conv.id, revision=rev_no, fields=merged_fields,
            signals=merged_signals, fingerprint=new_fp, missing=compute_missing(merged_fields),
            conflicts=merged_conflicts, intent=validated.get("intent"),
        )
        db.add(req)
        db.flush()
        for ev in evidence_events:
            db.add(FieldEvidence(
                id=ev.get("id") or None, tenant_id=tenant_id, conversation_id=conv.id, revision=rev_no,
                field=ev["field"], raw_value=ev.get("raw_value"), normalized_value=ev.get("normalized_value"),
                message_id=ev.get("message_id"), span=ev.get("span"), status=ev.get("status", "confirmed"),
                op=ev.get("op", "set"), supersedes_id=ev.get("supersedes_id"), locked=bool(ev.get("locked")),
                locked_by=ev.get("locked_by"), confidence=ev.get("confidence", "explicit"), reason=ev.get("reason"),
            ))
            if ev.get("supersedes_id") and ev.get("op") in ("set", "correct", "retract", "uncertain"):
                old_row = db.get(FieldEvidence, ev["supersedes_id"])
                if old_row is not None and old_row.status in ("confirmed", "uncertain"):
                    old_row.status = "superseded"
        conv.current_revision_id = req.id
    else:
        rev_no = revision_no

    # ---- stale confirmations + supersede old quotes
    if confirm_affecting:
        confs = (
            db.query(Confirmation)
            .filter(Confirmation.tenant_id == tenant_id, Confirmation.conversation_id == conv.id,
                    Confirmation.status.in_(("PENDING", "APPROVED")))
            .all()
        )
        for c in confs:
            before = {"status": c.status}
            c.status = "SUPERSEDED"
            c.revoked_at = now
            audit(db, tenant_id, "system", "confirmation.superseded", "confirmation", c.id,
                  reason="requirements changed: " + ",".join(quote_fields_changed), before=before,
                  after={"status": "SUPERSEDED"}, trace_id=trace_id)

    superseded_quotes = []
    if key_fields_changed:
        before_statuses = {
            q.id: q.status for q in db.query(Quote).filter(
                Quote.conversation_id == conv.id, Quote.status.in_(tuple(ACTIVE_QUOTE_STATUSES))).all()
        }
        superseded_quotes = supersede_quotes_for_conversation(db, conv, "REQUIREMENTS_CHANGED", trace_id)
        if superseded_quotes:
            audit(db, tenant_id, "system", "quote.superseded", "conversation", conv.id,
                  reason="requirements changed: " + ",".join(quote_fields_changed),
                  before={"quotes": before_statuses}, after={"superseded": [q.id for q in superseded_quotes]},
                  trace_id=trace_id)
    had_sent_quote = any(q.status in ("ISSUED", "SENT") for q in superseded_quotes) or conv.stage in ("QUOTED", "NEGOTIATING")

    # ---- evaluation
    quote_ctx = build_quote_ctx(db, tenant_id, conv.id, merged_fields, merged_signals, merged_conflicts, now)
    product = quote_ctx.get("product")
    turn_signals = validated.get("signals") or []
    turn_kinds = {s["kind"] for s in turn_signals if s.get("value", True)}
    turn_multi_sku = "multi_sku" in turn_kinds
    turn_callback = "callback_requested" in turn_kinds
    turn_claim = "customer_claims_approval" in turn_kinds
    callback_text = ""
    for s in turn_signals:
        if s["kind"] == "callback_requested":
            callback_text = s.get("span") or "稍后"
    if turn_multi_sku:
        quote_ctx["signals"] = {**quote_ctx["signals"], "multi_sku": {"value": True}}
    preview = evaluate_quote(quote_ctx, now)
    score = compute_score(merged_fields, merged_signals, merged_conflicts, int((product or {}).get("moq", 100)))
    missing = preview["missing"]
    intent = validated.get("intent", "other")

    qualified = (
        not missing
        and not any(c.get("type") in ("quantity_ambiguous", "quantity_uncertain", "country_ambiguous") for c in merged_conflicts)
    )
    has_lock_conflict = any(c.get("type") == "manual_lock" for c in merged_conflicts) or bool(lock_conflicts)
    has_late_conflict = any(c.get("type") == "late_message" for c in merged_conflicts) or bool(has_late_conflict_merge)

    if last_body and not is_reeval:
        pass

    # ---- control mode
    control = conv.control_mode
    if do_not_contact or intent == "stop":
        control = "BLOCKED"
    elif control == "HUMAN":
        control = "HUMAN"
    elif turn_multi_sku or intent == "after_sales" or has_lock_conflict or has_late_conflict:
        control = "REVIEW_REQUIRED"
    elif control == "REVIEW_REQUIRED":
        # a clean new turn releases review lock (lock conflicts are the exception, handled above)
        control = "AUTO"

    # ---- stage + next_action
    stage = conv.stage
    knowledge_refs: list[dict] = []
    knowledge_conflict = False
    next_action = "review_clarification"
    clarify_fields = clarification_fields(merged_fields, merged_conflicts, 2)
    stalled = False

    if conv.stage in ("WON", "LOST"):
        next_action = "manual_new_opportunity"
    elif do_not_contact or intent == "stop":
        next_action = "blocked_no_contact"
    elif intent == "after_sales":
        next_action = "human_after_sales"
        stage = conv.stage
    elif turn_multi_sku:
        next_action = "manual_split_inquiry"
        stage = conv.stage if conv.stage in ("NEW", "DISCOVERY", "NEGOTIATING") else conv.stage
    elif has_lock_conflict:
        next_action = "review_lock_conflict"
    elif has_late_conflict:
        next_action = "review_late_message"
    elif turn_callback:
        next_action = "confirm_callback_time"
    elif control == "HUMAN":
        next_action = "human_review_inbound"
    elif intent == "product_question":
        # knowledge branch
        from ..agent.knowledge import search_knowledge

        try:
            k = tool_runner.run("search_knowledge", search_knowledge, db, tenant_id, last_body,
                                merged_fields.get("sku"), contact_lang, now, include_internal=False, limit=3)
        except Exception:
            tool_failed = True
            k = {"docs": [], "conflicts": [], "eligible_count": 0}
        knowledge_refs = k["docs"]
        if stage in ("NEW", "DISCOVERY"):
            stage = "DISCOVERY"
        if k["conflicts"]:
            knowledge_conflict = True
            next_action = "verify_knowledge"
        elif k["docs"]:
            next_action = "review_knowledge_answer"
            doc = k["docs"][0]
            if conv.control_mode == "AUTO" or control == "AUTO":
                draft = Draft(
                    tenant_id=tenant_id, conversation_id=conv.id, purpose="knowledge_answer",
                    status="PENDING_APPROVAL", content=_knowledge_answer_text(doc, contact_lang), language=contact_lang,
                    template_key="knowledge_v1", content_hash=jhash({"text": _knowledge_answer_text(doc, contact_lang)}),
                )
                db.add(draft)
                db.flush()
        else:
            next_action = "verify_knowledge"
    else:
        if qualified:
            if key_fields_changed and had_sent_quote and superseded_quotes:
                stage = "NEGOTIATING"
            elif conv.stage in ("NEW", "DISCOVERY") and not (key_fields_changed and had_sent_quote):
                stage = "QUALIFIED"
            elif conv.stage == "NEGOTIATING":
                stage = "NEGOTIATING"
            elif conv.stage == "QUOTED" and key_fields_changed:
                stage = "NEGOTIATING"
            next_action = preview["next_action"]
        else:
            if conv.stage in ("NEW", "DISCOVERY"):
                stage = "DISCOVERY"
            # stalled clarification: same fields fingerprint clarified before
            prior = (
                db.query(Decision)
                .filter(Decision.tenant_id == tenant_id, Decision.conversation_id == conv.id)
                .order_by(Decision.created_at.desc())
                .limit(10)
                .all()
            )
            same = sum(1 for d in prior if "CLARIFY" in (d.reason_codes or [])
                       and (d.candidates or {}).get("fields_fingerprint") == new_fp)
            stalled = same >= 2
            next_action = "assist_clarification" if stalled else "review_clarification"

    # ---- drafts (only in AUTO; never for blocked / human / review-risk turns)
    allow_auto_draft = (
        control == "AUTO" and not turn_callback and not turn_multi_sku and intent not in ("after_sales", "stop", "product_question")
        and conv.stage not in ("WON", "LOST")
    )
    if allow_auto_draft and not qualified and clarify_fields and not stalled:
        text = _clarification_text(merged_fields, clarify_fields, contact_lang, contact_name)
        draft = Draft(
            tenant_id=tenant_id, conversation_id=conv.id, purpose="clarification", status="PENDING_APPROVAL",
            content=text, language=contact_lang, template_key="clarify_v1", content_hash=jhash({"text": text}),
        )
        db.add(draft)
        db.flush()

    if control == "HUMAN" and last_msg_id and not is_reeval:
        add_notice(db, tenant_id, conv.id, conv.owner_id, "manual_reminder",
                   "人工接管中：客户有新来信，请由当前接管人处理。旧自动任务不会恢复。",
                   f"human_inbound:{last_msg_id}", now)
    if turn_callback and last_msg_id:
        add_notice(db, tenant_id, conv.id, conv.owner_id, "callback_time",
                   f"客户表示“{callback_text}”再联系：已取消旧自动计划，请确认客户时区与具体日期后手动安排；若届时报价过期需重新核价。",
                   f"callback:{conv.id}:{last_msg_id}", now)
        audit(db, tenant_id, "system", "followup.callback_requested", "conversation", conv.id,
              reason=callback_text, after={"canceled": True}, trace_id=trace_id)

    # ---- handoff card
    triggers: list[str] = []
    priority = "medium"
    if score["band"] == "high":
        triggers.append("high_intent")
        priority = "high"
    if turn_multi_sku:
        triggers.append("multi_sku")
    if intent == "after_sales":
        triggers.append("after_sales")
    if has_lock_conflict:
        triggers.append("manual_lock")
    if has_late_conflict:
        triggers.append("late_message")
    if stalled:
        triggers.append("clarification_stalled")
    if next_action == "verify_knowledge":
        triggers.append("knowledge_conflict" if knowledge_conflict else "knowledge_missing")
    if turn_claim:
        triggers.append("customer_claim_unverified")
    if next_action == "manual_new_opportunity":
        triggers.append("new_inquiry_after_close")

    handoff_obj = None
    if triggers and control != "BLOCKED":
        extra_pending = []
        if next_action == "verify_knowledge":
            if knowledge_conflict:
                extra_pending.append({"code": "KNOWLEDGE_CONFLICT", "label": "两篇生效知识文档结论冲突，请人工核对来源后回复"})
            else:
                extra_pending.append({"code": "KNOWLEDGE_MISSING", "label": "知识库无已发布依据，需人工核实后回复"})
        pending = _pending_items(preview, merged_fields, merged_signals, merged_conflicts, extra_pending)
        suggestions = list(SUGGESTIONS.get(next_action, []))
        if turn_multi_sku:
            suggestions = list(SUGGESTIONS["manual_split_inquiry"]) + suggestions
        try:
            from ..agent.knowledge import search_playbooks

            pb_hits = tool_runner.run("search_playbooks", search_playbooks, db, tenant_id,
                                      last_body or (merged_fields.get("sku") or ""), stage, contact_lang, 2)
            if pb_hits:
                suggestions = suggestions + [f"参考已发布经验《{h['title']}》v{h['version']}：{h['suggested_reply']}" for h in pb_hits[:1]]
        except Exception:
            pass
        summary = _build_summary(db, conv, contact, merged_fields, merged_signals, preview, now, intent, knowledge_refs)
        ev = _evidence_entries(db, conv.id, batch, validated)
        handoff_obj, created_ho = _upsert_handoff(
            db, conv, reasons=triggers, priority=priority, summary=summary, evidence=ev, pending=pending,
            suggestions=suggestions, now=now,
        )
        if created_ho:
            enqueue_job(db, tenant_id=tenant_id, kind="SLA_REMINDER", dedupe_key=f"sla:{handoff_obj.id}",
                        due_at=handoff_obj.due_at, conversation_id=conv.id,
                        payload={"handoff_id": handoff_obj.id})
            audit(db, tenant_id, "system", "handoff.created", "handoff", handoff_obj.id,
                  after={"owner_id": handoff_obj.owner_id, "reasons": handoff_obj.reasons, "due_at": iso(handoff_obj.due_at)},
                  trace_id=trace_id)
        else:
            audit(db, tenant_id, "system", "handoff.updated", "handoff", handoff_obj.id,
                  after={"reasons": handoff_obj.reasons}, trace_id=trace_id)

    if control == "BLOCKED" and do_not_contact:
        for ho in db.query(Handoff).filter(Handoff.conversation_id == conv.id, Handoff.status == "OPEN").all():
            ho.status = "CLOSED"
            ho.closed_at = now
            ho.close_reason = "CONTACT_BLOCKED"

    # ---- internal note (Chinese summary) for timeline
    if not is_reeval:
        note = _build_summary(db, conv, contact, merged_fields, merged_signals, preview, now, intent, knowledge_refs)
        db.add(Message(
            tenant_id=tenant_id, conversation_id=conv.id, channel_account=conv.channel_account,
            provider_message_id=f"internal:{job['id']}", direction="internal_note", body=note,
            body_hash=jhash({"note": note}), language="zh", received_at=now, occurred_at=now,
            seq=conv.last_inbound_seq, order_no=next_order_no(db, conv.id), delivery_status="internal",
        ))

    # ---- conversation update
    conv.stage = stage
    conv.control_mode = control
    conv.next_action = next_action
    conv.priority_score = score["total"]
    conv.priority_band = score["band"]
    conv.version = conv.version + 1
    conv.last_activity_at = now
    if not is_reeval:
        conv.applied_through_seq = max(conv.applied_through_seq, last_seq)

    # ---- decision
    reason_codes: list[str] = []
    if next_action in ("review_clarification", "assist_clarification"):
        reason_codes.append("CLARIFY")
    reason_codes.extend(preview.get("blockers", []))
    if outcome.degraded:
        reason_codes.extend(outcome.reason_codes)
    if tool_failed:
        reason_codes.append("TOOL_FAILURE")
    if tool_runner.stopped_reason:
        reason_codes.append(tool_runner.stopped_reason)
    reason_codes.append(f"INTENT_{intent.upper()}")
    decision = Decision(
        tenant_id=tenant_id, conversation_id=conv.id, job_id=job["id"], message_id=last_msg_id,
        snapshot_version=conv.version - 1, model_mode=outcome.used_mode, model_name=outcome.model_name,
        prompt_version=outcome.prompt_version,
        candidates={
            "changes": validated.get("changes", []),
            "signals": validated.get("signals", []),
            "risks": validated.get("risks", []),
            "fields_fingerprint": new_fp,
            "clarify_fields": clarify_fields,
            "preview": {"decision": preview["decision"], "blockers": preview["blockers"],
                        "totals": preview.get("totals"), "next_action": preview["next_action"]},
            "knowledge_refs": [{"id": d["id"], "doc_key": d["doc_key"], "version": d["version"]} for d in knowledge_refs],
            "tools": tool_runner.summary(),
            "handoff_id": handoff_obj.id if handoff_obj else None,
        },
        validation={"accepted_changes": len(validated.get("changes", [])),
                    "rejected": validated.get("rejected", []),
                    "model_error": ";".join(outcome.errors) if outcome.errors else None,
                    "degraded": outcome.degraded, "attempts": outcome.calls},
        final_action=next_action, reason_codes=list(dict.fromkeys(reason_codes)), trace_id=trace_id,
    )
    db.add(decision)
    db.flush()

    # ---- finish job in same tx
    j = db.get(Job, job["id"])
    if j is not None and j.owner_token and j.state == "RUNNING":
        mark_job_done(db, j)

    audit(db, tenant_id, "system", "pipeline.processed", "conversation", conv.id,
          reason=next_action,
          after={"revision": rev_no, "stage": stage, "control_mode": control, "score": score["total"],
                 "next_action": next_action, "handoff_id": handoff_obj.id if handoff_obj else None,
                 "decision_id": decision.id},
          trace_id=trace_id)
    try:
        from ..observability.metrics import observe_inbound_to_next_action
        from ..v2.events import publish_event

        publish_event(db, tenant_id, "conversation.updated", "conversation", conv.id, version=conv.version,
                      payload={"stage": stage, "control_mode": control, "next_action": next_action,
                               "priority_score": score["total"]})
        observe_inbound_to_next_action(getattr(outcome, "duration_ms", 0) / 1000.0)
    except Exception:  # noqa: BLE001 - observability/events must never break business processing
        pass

    return {
        "result": "processed",
        "conversation_id": conv.id,
        "revision": rev_no,
        "stage": stage,
        "control_mode": control,
        "missing": missing,
        "priority_score": score["total"],
        "priority_band": score["band"],
        "next_action": next_action,
        "allow_dispatch": preview["public_price_allowed"],
        "blockers": preview["blockers"],
        "preview_totals": preview.get("totals"),
        "handoff_id": handoff_obj.id if handoff_obj else None,
        "decision_id": decision.id,
        "trace_id": trace_id,
    }


def process_sla_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    with ctx.db.tx() as db:
        ho = db.get(Handoff, job["payload"].get("handoff_id"))
        now = ctx.clock.now(db)
        if ho is not None and ho.status == "OPEN" and ho.due_at and now >= ho.due_at:
            add_notice(db, ho.tenant_id, ho.conversation_id, ho.owner_id, "sla",
                       f"高意向待办已超过 {int((now - ho.due_at).total_seconds() // 60)} 分钟未确认接单，请尽快处理。",
                       f"sla_notice:{ho.id}", ho.due_at)
        j = db.get(Job, job["id"])
        if j is not None and j.owner_token and j.state == "RUNNING":
            mark_job_done(db, j)
    return {"result": "sla_checked"}

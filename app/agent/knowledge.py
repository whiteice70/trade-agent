"""Knowledge base & playbook retrieval (structured SKU filter + keyword scoring)."""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy.orm import Session

from ..models import KnowledgeDoc, Playbook

STOPWORDS = {
    "the", "and", "for", "with", "you", "your", "our", "can", "could", "does", "is", "are", "what", "how",
    "this", "that", "have", "has", "about", "from", "will", "would", "please", "tell", "me", "it", "its",
    "they", "them", "their", "there", "any", "into", "per", "pcs", "yes", "not", "buy", "need",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> set[str]:
    text = (text or "").lower()
    tokens: set[str] = set()
    for w in _WORD_RE.findall(text):
        if len(w) >= 3 and w not in STOPWORDS:
            tokens.add(w)
            if w.endswith("s") and len(w) > 3:
                tokens.add(w[:-1])
    for seg in _CJK_RE.findall(text):
        for i in range(len(seg)):
            tokens.add(seg[i])
            if i + 1 < len(seg):
                tokens.add(seg[i:i + 2])
    return tokens


def _doc_text(d: KnowledgeDoc) -> str:
    return f"{d.title} {d.body}"


def _active(d: KnowledgeDoc, now: datetime) -> bool:
    if d.status != "PUBLISHED":
        return False
    if d.effective_from is not None and now < d.effective_from:
        return False
    if d.effective_to is not None and now >= d.effective_to:
        return False
    return True


def detect_packaging_conflicts(docs: list[KnowledgeDoc]) -> list[dict]:
    """Two active docs giving different pcs/carton for the same SKU are a conflict."""
    seen: dict[str, list[tuple[int, KnowledgeDoc]]] = {}
    for d in docs:
        m = re.search(r"(\d+)\s*(?:pcs|pieces|只|个)\s*(?:/|per)\s*(?:carton|箱)", d.body, flags=re.I)
        m2 = re.search(r"每箱\s*(\d+)", d.body)
        if m:
            n = int(m.group(1))
        elif m2:
            n = int(m2.group(1))
        else:
            continue
        key = d.sku or "_"
        seen.setdefault(key, []).append((n, d))
    conflicts = []
    for sku, items in seen.items():
        nums = sorted({n for n, _ in items})
        if len(nums) > 1:
            conflicts.append({"sku": sku, "values": nums, "docs": [{"id": d.id, "doc_key": d.doc_key, "title": d.title, "pcs_per_carton": n} for n, d in items]})
    return conflicts


def search_knowledge(
    db: Session,
    tenant_id: str,
    query: str,
    sku: str | None,
    language: str,
    now: datetime,
    *,
    include_internal: bool = False,
    limit: int = 3,
) -> dict:
    rows = (
        db.query(KnowledgeDoc)
        .filter(KnowledgeDoc.tenant_id == tenant_id, KnowledgeDoc.status == "PUBLISHED")
        .order_by(KnowledgeDoc.updated_at.desc())
        .all()
    )
    active = [d for d in rows if _active(d, now)]
    eligible = []
    for d in active:
        if not include_internal and d.disclosure_level != "public":
            continue
        if d.sku and sku and d.sku != sku:
            continue
        if d.sku and not sku:
            continue
        eligible.append(d)
    conflicts = detect_packaging_conflicts(eligible)
    q_tokens = tokenize(query)
    scored = []
    for d in eligible:
        text = _doc_text(d)
        d_tokens = tokenize(text)
        overlap = q_tokens & d_tokens
        score = sum(2 if len(t) >= 2 else 0.5 for t in overlap)
        if score <= 0:
            continue  # language/format bonuses must never create false relevance without lexical evidence
        if language and d.language == language:
            score += 0.1
        scored.append((score, d))
    scored.sort(key=lambda x: (-x[0], -x[1].version))
    top = scored[:limit]
    return {
        "docs": [
            {
                "id": d.id,
                "doc_key": d.doc_key,
                "title": d.title,
                "body": d.body,
                "sku": d.sku,
                "language": d.language,
                "disclosure_level": d.disclosure_level,
                "version": d.version,
                "source": d.source,
                "score": round(s, 2),
            }
            for s, d in top
        ],
        "conflicts": conflicts,
        "eligible_count": len(eligible),
    }


def search_playbooks(db: Session, tenant_id: str, query: str, stage: str | None, language: str | None, limit: int = 3) -> list[dict]:
    rows = (
        db.query(Playbook)
        .filter(Playbook.tenant_id == tenant_id, Playbook.status == "PUBLISHED")
        .order_by(Playbook.updated_at.desc())
        .all()
    )
    q_tokens = tokenize(query)
    scored = []
    for p in rows:
        tokens = tokenize(f"{p.title} {p.scenario} {p.suggested_reply} {p.stage or ''}")
        score = len(q_tokens & tokens)
        if stage and p.stage and p.stage == stage:
            score += 2
        if language and p.language == language:
            score += 0.5
        if score > 0:
            scored.append((score, p))
    scored.sort(key=lambda x: -x[0])
    return [
        {"id": p.id, "title": p.title, "scenario": p.scenario, "stage": p.stage, "suggested_reply": p.suggested_reply,
         "prohibited": p.prohibited, "evidence": p.evidence, "language": p.language, "version": p.version}
        for _, p in scored[:limit]
    ]

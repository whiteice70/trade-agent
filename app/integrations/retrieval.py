"""Hybrid retrieval: PostgreSQL full-text + pgvector, RRF fusion, immediate withdrawal filtering, keyword fallback."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..models import KnowledgeChunk, KnowledgeDoc
from ..utils import iso, utcnow
from .embeddings import EMBEDDING_DIM, EMBEDDING_MODEL, embed_text, tokenize, vector_literal

CHUNK_CHARS = 480


def _is_pg(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def search_text_of(content: str) -> str:
    return " ".join(dict.fromkeys(tokenize(content)))


def split_chunks(title: str, body: str, max_chars: int = CHUNK_CHARS) -> list[str]:
    text_body = (body or "").strip()
    if not text_body:
        return []
    parts = [p.strip() for p in re.split(r"\n\s*\n|\n(?=#)|(?<=[。！？.!?])\s+", text_body) if p and p.strip()]
    chunks: list[str] = []
    cur = ""
    for part in parts:
        if len(cur) + len(part) + 1 <= max_chars:
            cur = (cur + "\n" + part).strip() if cur else part
        else:
            if cur:
                chunks.append(cur)
            while len(part) > max_chars:
                chunks.append(part[:max_chars])
                part = part[max_chars:]
            cur = part
    if cur:
        chunks.append(cur)
    return chunks or [text_body[:max_chars]]


def index_document(ctx, db: Session, doc: KnowledgeDoc, *, embed: bool = True) -> list[KnowledgeChunk]:
    """Create/replace chunks for a document version. Embedding failures keep the chunk keyword-searchable."""
    old = db.query(KnowledgeChunk).filter(KnowledgeChunk.doc_id == doc.id,
                                          KnowledgeChunk.doc_version == doc.version).all()
    for o in old:
        db.delete(o)
    db.flush()
    now = ctx.clock.now(db) if hasattr(ctx, "clock") else utcnow()
    out: list[KnowledgeChunk] = []
    for i, piece in enumerate(split_chunks(doc.title, doc.body)):
        content = f"{doc.title}\n{piece}"
        ch = KnowledgeChunk(
            tenant_id=doc.tenant_id, doc_id=doc.id, doc_version=doc.version, doc_status=doc.status, doc_key=doc.doc_key,
            title=doc.title, sku=doc.sku, language=doc.language, disclosure_level=doc.disclosure_level,
            effective_from=doc.effective_from, effective_to=doc.effective_to, chunk_index=i, content=content,
            content_hash=hashlib.sha256(content.encode()).hexdigest(), search_text=search_text_of(content),
            embedding_model=EMBEDDING_MODEL, embedding_dim=EMBEDDING_DIM, embedding_status="PENDING",
            created_at=now, updated_at=now,
        )
        db.add(ch)
        db.flush()
        if _is_pg(db) and embed:
            try:
                vec = embed_text(content, EMBEDDING_DIM)
                db.execute(text("UPDATE knowledge_chunks SET embedding = CAST(:v AS vector), embedding_status = 'READY' "
                                "WHERE id = :id"), {"v": vector_literal(vec), "id": ch.id})
                ch.embedding_status = "READY"
            except Exception:  # noqa: BLE001 - vector arm is optional; keyword search remains available
                ch.embedding_status = "FAILED"
        else:
            ch.embedding_status = "SKIPPED" if not _is_pg(db) else "PENDING"
        out.append(ch)
    db.flush()
    return out


def mark_document_retired(db: Session, doc: KnowledgeDoc) -> None:
    db.query(KnowledgeChunk).filter(KnowledgeChunk.doc_id == doc.id).update(
        {KnowledgeChunk.doc_status: "RETIRED"}, synchronize_session=False)
    db.flush()


def reindex_tenant(ctx, db: Session, tenant_id: str) -> dict:
    docs = (db.query(KnowledgeDoc).filter(KnowledgeDoc.tenant_id == tenant_id,
                                          KnowledgeDoc.status == "PUBLISHED").all())
    total_chunks = 0
    for d in docs:
        total_chunks += len(index_document(ctx, db, d))
    return {"docs": len(docs), "chunks": total_chunks}


def _scope_sql(allow_internal: bool) -> str:
    return "" if allow_internal else " AND kc.disclosure_level = 'public'"


def hybrid_search(ctx, db: Session, tenant_id: str, query: str, *, sku: str | None = None,
                  language: str | None = None, allow_internal: bool = False, now: datetime | None = None,
                  top_k: int | None = None, k: int | None = None, top_each: int | None = None,
                  vector_arm: bool = True) -> dict:
    """Return up to top_k fused chunks with citations; filters tenant/SKU/disclosure/effective time/status at read."""
    s = ctx.settings
    now = now or (ctx.clock.now(db) if hasattr(ctx, "clock") else utcnow())
    top_k = top_k or s.rag_top_k
    k = k or s.rag_rrf_k
    top_each = top_each or s.rag_top_each
    debug: dict = {"degraded": None, "fts_hits": 0, "vector_hits": 0, "withdrawn_filtered": True}
    where = ["kc.tenant_id = :tid", "d.status = 'PUBLISHED'", "d.version = kc.doc_version"]
    params: dict = {"tid": tenant_id, "now": now}
    if sku:
        where.append("(kc.sku = :sku OR kc.sku IS NULL)")
        params["sku"] = sku
    if language:
        where.append("(kc.language = :lang OR kc.language IS NULL)")
        params["lang"] = language
    where.append("(d.effective_from IS NULL OR d.effective_from <= :now)")
    where.append("(d.effective_to IS NULL OR d.effective_to >= :now)")
    base = " FROM knowledge_chunks kc JOIN knowledge_docs d ON d.id = kc.doc_id WHERE " + " AND ".join(where) + _scope_sql(allow_internal)
    fts_rows: list[tuple[str, float]] = []
    vec_rows: list[tuple[str, float]] = []
    tokens = list(dict.fromkeys(tokenize(query)))[:40]
    if _is_pg(db):
        if tokens:
            tsq = " | ".join(t.replace("'", "") for t in tokens if t.replace("'", ""))
            sql = ("SELECT kc.id, ts_rank_cd(kc.tsv, to_tsquery('simple', :tsq)) AS score" + base +
                   " AND kc.tsv @@ to_tsquery('simple', :tsq) ORDER BY score DESC, kc.id LIMIT :lim")
            try:
                rows = db.execute(text(sql), {**params, "tsq": tsq, "lim": top_each}).all()
                fts_rows = [(r[0], float(r[1] or 0)) for r in rows]
            except Exception:  # noqa: BLE001
                db.rollback() if False else None
                fts_rows = []
        if vector_arm and s.enable_vector_search:
            try:
                qv = vector_literal(embed_text(query, EMBEDDING_DIM))
                vsql = ("SELECT kc.id, 1 - (kc.embedding <=> CAST(:qv AS vector)) AS score" + base +
                        " AND kc.embedding IS NOT NULL AND kc.embedding_status = 'READY' AND kc.embedding_model = :em "
                        "ORDER BY kc.embedding <=> CAST(:qv AS vector) LIMIT :lim")
                rows = db.execute(text(vsql), {**params, "qv": qv, "em": EMBEDDING_MODEL, "lim": top_each}).all()
                vec_rows = [(r[0], float(r[1] or 0)) for r in rows]
            except Exception:  # noqa: BLE001 - vector service unavailable: keyword-only degradation
                debug["degraded"] = "vector_fallback_keyword"
                vec_rows = []
        elif not s.enable_vector_search:
            debug["degraded"] = "vector_disabled_keyword_only"
    else:
        # SQLite fallback: lexical token overlap only (no pgvector); keeps unit/demo paths functional
        qset = set(tokens)
        rows = db.execute(text("SELECT kc.id, kc.search_text, kc.content" + base), params).all()
        scored = []
        for r in rows:
            dset = set((r[1] or "").split())
            overlap = len(qset & dset)
            if overlap:
                scored.append((r[0], overlap / max(1, len(qset))))
        scored.sort(key=lambda x: -x[1])
        fts_rows = scored[:top_each]
        debug["degraded"] = "sqlite_lexical_only"
    debug["fts_hits"] = len(fts_rows)
    debug["vector_hits"] = len(vec_rows)
    fused: dict[str, float] = {}
    ranks: dict[str, dict] = {}
    for arm, rows in (("fts", fts_rows), ("vec", vec_rows)):
        for rank, (cid, score) in enumerate(rows, start=1):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
            ranks.setdefault(cid, {})[arm] = {"rank": rank, "score": round(score, 4)}
    if not fused:
        return {"chunks": [], "citations": [], "debug": debug, "query": query}
    top_ids = sorted(fused.items(), key=lambda x: (-x[1], x[0]))[:top_k]
    chunks = []
    for cid, score in top_ids:
        c = db.get(KnowledgeChunk, cid)
        d = db.get(KnowledgeDoc, c.doc_id)
        if c is None or d is None or d.status != "PUBLISHED":
            continue  # defensive re-check: withdrawn documents can never surface even if a stale index lists them
        chunks.append({
            "chunk_id": c.id, "doc_id": c.doc_id, "doc_key": c.doc_key, "doc_version": c.doc_version,
            "title": c.title, "content": c.content, "sku": c.sku, "language": c.language, "chunk_index": c.chunk_index,
            "content_hash": c.content_hash, "source": d.source, "score": round(score, 6), "ranks": ranks.get(cid, {}),
            "embedding_status": c.embedding_status,
        })
    citations = [{"doc_key": c["doc_key"], "doc_version": c["doc_version"], "chunk_id": c["chunk_id"],
                  "title": c["title"], "excerpt": c["content"][:160], "source": c["source"]} for c in chunks]
    return {"chunks": chunks, "citations": citations, "debug": debug, "query": query}

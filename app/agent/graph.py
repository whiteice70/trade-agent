"""LangGraph orchestration for human-approved draft decisions with durable checkpoints.

Only orchestration lives here: pricing formulas, permission checks and approval rules stay in domain functions.
A run pauses (WAITING_HUMAN) with a snapshot of what the human is approving (draft hash, requirement revision,
inbound sequence). Resuming re-loads fresh evidence from PostgreSQL and rejects a stale approval if the customer
changed requirements/messages in the meantime; a second graph version can recompute from the business snapshot.
"""
from __future__ import annotations

import time
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from ..db import tenant_scope
from ..models import Conversation, Draft, GraphCheckpoint, GraphRun, Membership, Requirement
from ..services import drafts as drafts_svc
from ..services.audit import audit
from ..utils import iso, new_id, utcnow


class GraphState(TypedDict, total=False):
    tenant_ref: str
    conversation_id: str
    run_id: str
    draft_id: str
    graph_version: str
    policy_version: str
    inbound_seq: int
    requirement_revision: int
    draft_content_hash: str | None
    draft_status: str | None
    evidence_refs: list
    remaining_budget: int | None
    pending_actions: list
    pending_action: str | None
    pending_payload: dict
    status: str
    exit_reason: str | None
    facts: list
    citations: list
    tool_summary: list
    cost_micros: int | None
    cost_source: str | None
    durations_ms: dict
    model_proposal: dict
    final_action: str | None
    refusals: list
    approval: dict
    approval_applied: bool
    needs_human: bool
    attempt: int
    nodes: list


class _Runtime:
    def __init__(self, ctx, tenant_id: str, run_id: str, trace_id: str | None, attempt: int):
        self.ctx = ctx
        self.tenant_id = tenant_id
        self.run_id = run_id
        self.trace_id = trace_id
        self.attempt = attempt
        self.timings: dict[str, int] = {}

    def save_checkpoint(self, step: str, state: dict) -> None:
        with tenant_scope(self.tenant_id):
            with self.ctx.db.tx(tenant_id=self.tenant_id) as db:
                step_name = step if self.attempt <= 1 else f"{step}@{self.attempt}"
                existing = (db.query(GraphCheckpoint).filter(GraphCheckpoint.run_id == self.run_id,
                                                             GraphCheckpoint.step == step_name).first())
                safe_state = {k: v for k, v in state.items() if k != "nodes"}
                if existing is not None:
                    existing.state = safe_state
                else:
                    db.add(GraphCheckpoint(tenant_id=self.tenant_id, run_id=self.run_id, checkpoint_id=new_id("ck_"),
                                           step=step_name, graph_version=state.get("graph_version") or "graph-v2",
                                           state=safe_state, expires_at=None))


def _build_graph(runtime: _Runtime):
    ctx = runtime.ctx
    tenant_id = runtime.tenant_id

    def load_evidence(state: GraphState) -> dict:
        t0 = time.monotonic()
        with tenant_scope(tenant_id):
            with ctx.db.session() as db:
                conv = db.get(Conversation, state["conversation_id"])
                draft = db.get(Draft, state["draft_id"])
                rev = db.get(Requirement, conv.current_revision_id) if conv and conv.current_revision_id else None
                facts = []
                if conv is not None:
                    facts.append({"kind": "conversation", "conversation_id": conv.id,
                                  "inbound_seq": conv.last_inbound_seq, "stage": conv.stage,
                                  "control_mode": conv.control_mode, "owner_id": conv.owner_id})
                if rev is not None:
                    facts.append({"kind": "requirement", "revision": rev.revision, "fields": rev.fields or {},
                                  "fingerprint": rev.fingerprint})
                if draft is not None:
                    facts.append({"kind": "draft", "draft_id": draft.id, "status": draft.status,
                                  "content_hash": draft.content_hash, "version": draft.version,
                                  "purpose": draft.purpose, "quote_id": draft.quote_id})
                out = {
                    "tenant_ref": tenant_id[:8], "graph_version": ctx.settings.graph_version,
                    "policy_version": (draft.policy_version if hasattr(draft, "policy_version") else "A-v1") or "A-v1",
                    "inbound_seq": conv.last_inbound_seq if conv else 0,
                    "requirement_revision": rev.revision if rev else 0,
                    "draft_content_hash": draft.content_hash if draft else None,
                    "draft_status": draft.status if draft else None,
                    "facts": facts,
                    "evidence_refs": [x.get("conversation_id") or x.get("draft_id") or x.get("revision") for x in facts],
                    "status": "RUNNING", "exit_reason": None if draft and conv else "EVIDENCE_MISSING",
                    "pending_actions": [], "remaining_budget": None, "refusals": state.get("refusals") or [],
                }
                if draft is None or conv is None:
                    out["final_action"] = "none"
        runtime.timings["load_evidence"] = int((time.monotonic() - t0) * 1000)
        return out

    def gates(state: GraphState) -> dict:
        if state.get("exit_reason"):
            return {"needs_human": False}
        if state.get("draft_status") in ("CANCELLED", "SUPERSEDED", "FAILED", "QUEUED"):
            if not state.get("approval"):
                return {"needs_human": False, "exit_reason": "DRAFT_NOT_APPROVABLE", "final_action": "none",
                        "status": "BLOCKED"}
            # resuming an old approval: let await_human compare scopes against fresh evidence first; a changed
            # draft/revision must surface as STALE_APPROVAL rather than a generic state error
            return {"needs_human": True}
        return {"needs_human": True}

    def route_after_gates(state: GraphState) -> str:
        if state.get("exit_reason"):
            return END
        return "await_human"

    def await_human(state: GraphState) -> dict:
        approval = state.get("approval") or None
        if not approval:
            pending = {"draft_id": state["draft_id"], "draft_content_hash": state.get("draft_content_hash"),
                       "input_revision": state.get("requirement_revision"),
                       "inbound_seq": state.get("inbound_seq"), "scope": "approve_draft"}
            return {"status": "WAITING_HUMAN", "pending_action": "approve_draft", "pending_payload": pending,
                    "pending_actions": [pending]}
        # resuming with a human approval: compare against FRESH evidence loaded in this execution
        refusals = list(state.get("refusals") or [])
        mismatch = []
        if approval.get("input_revision") != state.get("requirement_revision"):
            mismatch.append(f"revision {approval.get('input_revision')} != {state.get('requirement_revision')}")
        if approval.get("inbound_seq") != state.get("inbound_seq"):
            mismatch.append(f"inbound_seq {approval.get('inbound_seq')} != {state.get('inbound_seq')}")
        if approval.get("content_hash") != state.get("draft_content_hash"):
            mismatch.append("draft content hash changed")
        if state.get("draft_status") not in ("PENDING_APPROVAL", "APPROVED"):
            mismatch.append(f"draft status is now {state.get('draft_status')}")
        if mismatch:
            refusals.append({"code": "STALE_APPROVAL", "detail": "; ".join(mismatch)})
            audit_ctx = {"trace_id": runtime.trace_id}
            with tenant_scope(tenant_id):
                with ctx.db.tx(tenant_id=tenant_id) as db:
                    audit(db, tenant_id, approval.get("approved_by") or "system", "graph.approval_rejected",
                          "graph_run", runtime.run_id, reason="; ".join(mismatch),
                          after={"code": "STALE_APPROVAL", "mismatch": mismatch}, trace_id=runtime.trace_id)
            return {"status": "BLOCKED", "exit_reason": "STALE_APPROVAL", "final_action": "none",
                    "pending_action": None, "pending_actions": [], "refusals": refusals, "needs_human": False}
        approved_by = approval.get("approved_by")
        with tenant_scope(tenant_id):
            with ctx.db.session() as db:
                member = (db.query(Membership).filter(Membership.tenant_id == tenant_id,
                                                      Membership.user_id == approved_by).first())
                allowed = bool(member and member.enabled and member.role in ("salesperson", "manager"))
        if not allowed:
            refusals.append({"code": "APPROVER_NOT_ACTIVE", "detail": "approver is not an enabled sales member"})
            return {"status": "BLOCKED", "exit_reason": "APPROVER_NOT_ACTIVE", "final_action": "none",
                    "pending_action": None, "pending_actions": [], "refusals": refusals, "needs_human": False}
        # apply the domain approval function (idempotent for an already-approved identical hash)
        with tenant_scope(tenant_id):
            with ctx.db.tx(tenant_id=tenant_id) as db:
                draft = db.get(Draft, state["draft_id"])
                if draft is None:
                    return {"status": "BLOCKED", "exit_reason": "DRAFT_MISSING", "final_action": "none",
                            "pending_action": None, "pending_actions": [], "needs_human": False}
                drafts_svc.approve_draft(ctx, db, draft, content_hash=approval["content_hash"], actor_id=approved_by,
                                         reason=approval.get("reason") or "graph human approval",
                                         trace_id=runtime.trace_id)
                audit(db, tenant_id, approved_by, "graph.approval_applied", "graph_run", runtime.run_id,
                      after={"draft_id": draft.id, "approval_scope": "approve_draft",
                             "input_revision": state.get("requirement_revision"), "inbound_seq": state.get("inbound_seq"),
                             "content_hash": approval["content_hash"]}, trace_id=runtime.trace_id)
        return {"approval_applied": True, "status": "RUNNING", "exit_reason": None, "final_action": "approve_draft",
                "pending_action": None, "pending_actions": [], "refusals": refusals, "needs_human": False}

    def route_after_human(state: GraphState) -> str:
        if state.get("status") in ("WAITING_HUMAN", "BLOCKED", "FAILED") or state.get("exit_reason"):
            return END
        return "finalize"

    def finalize(state: GraphState) -> dict:
        return {"status": "DONE", "exit_reason": state.get("exit_reason") or "HUMAN_APPROVED",
                "final_action": state.get("final_action") or "approve_draft",
                "pending_action": None, "pending_actions": [],
                "model_proposal": {"suggested_action": "approve_draft", "source": "domain-rules"},
                "citations": state.get("citations") or [], "tool_summary": state.get("tool_summary") or [],
                "cost_micros": 0, "cost_source": "no_external_call"}

    def wrap(name: str, fn):
        def inner(state: GraphState) -> dict:
            t0 = time.monotonic()
            update = fn(state) or {}
            elapsed = int((time.monotonic() - t0) * 1000)
            merged = {**state, **update}
            timings = dict(merged.get("durations_ms") or {})
            timings[name] = elapsed
            merged["durations_ms"] = timings
            nodes = list(merged.get("nodes") or [])
            nodes.append({"node": name, "at": iso(utcnow()), "duration_ms": elapsed,
                          "status": merged.get("status"), "exit_reason": merged.get("exit_reason")})
            merged["nodes"] = nodes
            runtime.save_checkpoint(name, merged)
            return {**update, "durations_ms": timings, "nodes": nodes}

        return inner

    builder = StateGraph(GraphState)
    builder.add_node("load_evidence", wrap("load_evidence", load_evidence))
    builder.add_node("gates", wrap("gates", gates))
    builder.add_node("await_human", wrap("await_human", await_human))
    builder.add_node("finalize", wrap("finalize", finalize))
    builder.add_edge(START, "load_evidence")
    builder.add_edge("load_evidence", "gates")
    builder.add_conditional_edges("gates", route_after_gates, {"await_human": "await_human", END: END})
    builder.add_conditional_edges("await_human", route_after_human, {"finalize": "finalize", END: END})
    builder.add_edge("finalize", END)
    return builder.compile()


def _persist_run(ctx, tenant_id: str, run_row_id: str, state: dict, runtime: _Runtime, status: str,
                 exit_reason: str | None) -> dict:
    now = utcnow()
    with tenant_scope(tenant_id):
        with ctx.db.tx(tenant_id=tenant_id) as db:
            run = db.get(GraphRun, run_row_id)
            if run is None:
                return {"ok": False}
            run.status = status
            run.exit_reason = exit_reason
            run.pending_action = state.get("pending_action")
            run.pending_payload = state.get("pending_payload") or {}
            run.state = {k: v for k, v in state.items() if k != "nodes"}
            run.graph_nodes = state.get("nodes") or []
            run.input_revision = state.get("requirement_revision") or 0
            run.inbound_seq = state.get("inbound_seq") or 0
            run.checkpoint_ref = (state.get("nodes") or [{}])[-1].get("node")
            if status in ("DONE", "BLOCKED", "FAILED", "CANCELLED"):
                run.finished_at = now
            return _view(run)


def _view(run: GraphRun) -> dict:
    st = run.state or {}
    return {
        "run_id": run.run_id, "id": run.id, "conversation_id": run.conversation_id, "draft_id": st.get("draft_id"),
        "graph_version": run.graph_version, "status": run.status, "exit_reason": run.exit_reason,
        "pending_action": run.pending_action, "pending_payload": run.pending_payload or {},
        "input_revision": run.input_revision, "inbound_seq": run.inbound_seq,
        "draft_content_hash": st.get("draft_content_hash"), "final_action": st.get("final_action"),
        "approval_applied": bool(st.get("approval_applied")), "refusals": st.get("refusals") or [],
        "nodes": run.graph_nodes or [], "durations_ms": st.get("durations_ms") or {},
        "checkpoint_ref": run.checkpoint_ref, "created_at": iso(run.created_at), "updated_at": iso(run.updated_at),
        "finished_at": iso(run.finished_at),
    }


def start_graph_run(ctx, tenant_id: str, conversation_id: str, draft_id: str, *, trace_id: str | None = None) -> dict:
    run_id = new_id("gr_")
    now = utcnow()
    with tenant_scope(tenant_id):
        with ctx.db.tx(tenant_id=tenant_id) as db:
            conv = db.get(Conversation, conversation_id)
            draft = db.get(Draft, draft_id)
            if conv is None or conv.tenant_id != tenant_id or draft is None or draft.tenant_id != tenant_id \
                    or draft.conversation_id != conversation_id:
                from ..errors import NotFoundError

                raise NotFoundError("会话或草稿不存在")
            db.add(GraphRun(id=new_id(), tenant_id=tenant_id, conversation_id=conversation_id, run_id=run_id,
                            graph_version=ctx.settings.graph_version, status="RUNNING", state={"draft_id": draft_id},
                            created_at=now, updated_at=now))
            db.flush()
            run_row_id = db.query(GraphRun).filter(GraphRun.run_id == run_id).one().id
            audit(db, tenant_id, "system", "graph.run_started", "graph_run", run_id,
                  after={"conversation_id": conversation_id, "draft_id": draft_id,
                         "graph_version": ctx.settings.graph_version}, trace_id=trace_id)
    runtime = _Runtime(ctx, tenant_id, run_row_id, trace_id, attempt=1)
    graph = _build_graph(runtime)
    initial: GraphState = {"conversation_id": conversation_id, "draft_id": draft_id,
                           "graph_version": ctx.settings.graph_version, "run_id": run_id, "attempt": 1,
                           "durations_ms": {}, "nodes": [], "refusals": []}
    final = graph.invoke(initial)
    status = final.get("status") or "FAILED"
    return _persist_run(ctx, tenant_id, run_row_id, dict(final), runtime, status, final.get("exit_reason"))


def resume_graph_run(ctx, tenant_id: str, run_id_or_id: str, *, approved_by: str, reason: str | None = None,
                     trace_id: str | None = None) -> dict:
    with tenant_scope(tenant_id):
        with ctx.db.session() as db:
            run = (db.query(GraphRun).filter(GraphRun.tenant_id == tenant_id,
                                             GraphRun.run_id == run_id_or_id).first())
            if run is None:
                run = db.get(GraphRun, run_id_or_id)
            if run is None or run.tenant_id != tenant_id:
                from ..errors import NotFoundError

                raise NotFoundError("graph run 不存在")
            if run.status != "WAITING_HUMAN":
                from ..errors import PreconditionError

                raise PreconditionError(f"graph run 状态为 {run.status}，不在人工等待点，不能恢复", code="RUN_NOT_WAITING")
            run_row_id = run.id
            pending = dict(run.pending_payload or {})
            conv_id = run.conversation_id
            draft_id = (run.state or {}).get("draft_id")
            attempt = int((run.state or {}).get("attempt") or 1) + 1
            old_nodes = list(run.graph_nodes or [])
    approval = {"approved_by": approved_by, "content_hash": pending.get("draft_content_hash"),
                "input_revision": pending.get("input_revision"), "inbound_seq": pending.get("inbound_seq"),
                "scope": pending.get("scope"), "reason": reason, "approved_at": iso(utcnow())}
    runtime = _Runtime(ctx, tenant_id, run_row_id, trace_id, attempt=attempt)
    runtime.timings = {}
    graph = _build_graph(runtime)
    initial: GraphState = {"conversation_id": conv_id, "draft_id": draft_id,
                           "graph_version": ctx.settings.graph_version, "run_id": run_id_or_id, "attempt": attempt,
                           "durations_ms": {}, "nodes": list(old_nodes), "refusals": [], "approval": approval}
    final = graph.invoke(initial)
    status = final.get("status") or "FAILED"
    out = _persist_run(ctx, tenant_id, run_row_id, dict(final), runtime, status, final.get("exit_reason"))
    with tenant_scope(tenant_id):
        with ctx.db.tx(tenant_id=tenant_id) as db:
            audit(db, tenant_id, approved_by, "graph.run_resumed", "graph_run", run_id_or_id,
                  reason=reason, after={"status": status, "exit_reason": out.get("exit_reason"),
                                        "approval_applied": out.get("approval_applied"), "attempt": attempt},
                  trace_id=trace_id)
    return out


def get_graph_run(ctx, tenant_id: str, run_id: str) -> dict | None:
    with tenant_scope(tenant_id):
        with ctx.db.session() as db:
            run = (db.query(GraphRun).filter(GraphRun.tenant_id == tenant_id, GraphRun.run_id == run_id).first()
                   or db.query(GraphRun).filter(GraphRun.tenant_id == tenant_id, GraphRun.id == run_id).first())
            return _view(run) if run else None

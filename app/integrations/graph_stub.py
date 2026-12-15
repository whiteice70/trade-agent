"""Local Microsoft Graph mail protocol double (delta sync, drafts, send 202, sent items, NDR/auto-reply shapes).

NOT a real Microsoft service. It mirrors the subset of Graph semantics used by the reference adapter so
pagination, delta tokens, 410 SyncStateNotFound, 202 Accepted and sent-copy verification can be tested
without an enterprise mailbox. Run standalone:
    uvicorn app.integrations.graph_stub:app --host 127.0.0.1 --port 58081
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

TOKEN = os.environ.get("GRAPH_STUB_TOKEN", "graph-stub-token-1234567890")
MAILBOX = os.environ.get("GRAPH_STUB_MAILBOX", "sales@demo.example")


def _iso(dt: datetime | None = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode().rstrip("=")


def _unb64(tok: str):
    try:
        return json.loads(base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)).decode())
    except Exception:  # noqa: BLE001
        return None


class GraphState:
    def __init__(self) -> None:
        self.folders: dict[str, list[dict]] = {"inbox": [], "sentitems": [], "drafts": []}
        self.gen: dict[str, int] = {"inbox": 1, "sentitems": 1, "drafts": 1}
        self.submissions: list[dict] = []   # every POST .../send call observed
        self.calls: list[dict] = []         # admin/test observability
        self.mode: str = "ok"               # ok | fail_503 | rate_limit | unauth
        self.hidden_in_sent: set[str] = set()  # simulate sent copy not yet visible in Sent Items
        self.suppress_sent_copy: bool = False    # 202 accepted but Sent Items copy never appears
        self.drafts: dict[str, dict] = {}
        self.inject_seq: int = 0

    def reset(self) -> None:
        self.__init__()


STATE = GraphState()
app = FastAPI(title="TradeDesk Graph mail protocol double", docs_url=None, redoc_url=None)


def _auth(request: Request) -> JSONResponse | None:
    if STATE.mode == "unauth":
        return JSONResponse({"error": {"code": "InvalidAuthenticationToken", "message": "simulated auth failure"}}, status_code=401)
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return JSONResponse({"error": {"code": "InvalidAuthenticationToken", "message": "missing or invalid bearer token"}}, status_code=401)
    return None


def _base(request: Request) -> str:
    return os.environ.get("GRAPH_STUB_PUBLIC_BASE") or str(request.base_url).rstrip("/")


def _folder_of(request: Request) -> str:
    return "sentitems" if "/sentitems" in request.url.path else "inbox"


def _delta_response(request: Request, folder: str, messages: list[dict], offset: int, top: int, snap: int, gen: int):
    page = messages[offset:offset + top]
    nxt = offset + top
    base = _base(request)
    body = {"@odata.context": f"{base}/v1.0/$metadata#users('{MAILBOX}')/mailFolders('{folder}')/messages"}
    if nxt < len(messages):
        tok = _b64({"k": "next", "folder": folder, "snap": snap, "gen": gen, "offset": nxt})
        body["@odata.nextLink"] = f"{base}/v1.0/users/{MAILBOX}/mailFolders/{folder}/messages/delta?$skiptoken={tok}&$top={top}"
    else:
        tok = _b64({"k": "delta", "folder": folder, "snap": snap, "gen": gen})
        body["@odata.deltaLink"] = f"{base}/v1.0/users/{MAILBOX}/mailFolders/{folder}/messages/delta?$deltatoken={tok}&$top={top}"
    body["value"] = page
    return body


@app.get("/health/live")
def live():
    return {"ok": True, "service": "graph-stub"}


@app.get("/_admin/state")
def admin_state():
    return {"folders": STATE.folders, "submissions": STATE.submissions, "calls": STATE.calls[-50:],
            "mode": STATE.mode, "hidden_in_sent": sorted(STATE.hidden_in_sent), "gen": STATE.gen,
            "counts": {k: len(v) for k, v in STATE.folders.items()}}


@app.post("/_admin/reset")
def admin_reset():
    STATE.reset()
    return {"ok": True}


@app.post("/_admin/mode")
async def admin_mode(request: Request):
    body = await request.json()
    if "mode" in body:
        STATE.mode = body.get("mode", "ok")
    if "suppress_sent_copy" in body:
        STATE.suppress_sent_copy = bool(body["suppress_sent_copy"])
    return {"ok": True, "mode": STATE.mode, "suppress_sent_copy": STATE.suppress_sent_copy}


@app.post("/_admin/expire-tokens")
async def admin_expire(request: Request):
    body = await request.json()
    folder = body.get("folder", "inbox")
    STATE.gen[folder] = STATE.gen.get(folder, 1) + 1
    return {"ok": True, "gen": STATE.gen[folder]}


@app.post("/_admin/hide-in-sent")
async def admin_hide(request: Request):
    body = await request.json()
    ids = body.get("internet_message_ids") or []
    if body.get("clear"):
        STATE.hidden_in_sent.clear()
    else:
        STATE.hidden_in_sent.update(ids)
    return {"ok": True, "hidden": sorted(STATE.hidden_in_sent)}


@app.post("/_admin/inject")
async def admin_inject(request: Request):
    """Inject a raw message into a folder. Used by protocol tests."""
    body = await request.json()
    folder = body.get("folder", "inbox")
    msgs = []
    for m in body.get("messages") or []:
        msg = normalize_message(m, folder)
        STATE.folders.setdefault(folder, []).append(msg)
        msgs.append(msg)
    return {"ok": True, "ids": [m["id"] for m in msgs], "count": len(STATE.folders.get(folder, []))}


def normalize_message(m: dict, folder: str) -> dict:
    mid = m.get("id") or ("gr_" + secrets.token_hex(8))
    if m.get("receivedDateTime"):
        received = m["receivedDateTime"]
    else:
        STATE.inject_seq += 1
        received = (datetime.now(timezone.utc) + timedelta(seconds=STATE.inject_seq)).strftime("%Y-%m-%dT%H:%M:%SZ")
    msg = {
        "id": mid,
        "internetMessageId": m.get("internetMessageId") or f"<{mid}@stub.demo.example>",
        "conversationId": m.get("conversationId") or "conv_" + secrets.token_hex(4),
        "inReplyTo": m.get("inReplyTo"),
        "subject": m.get("subject") or "",
        "body": {"contentType": (m.get("body") or {}).get("contentType", "text") if isinstance(m.get("body"), dict) else "text",
                 "content": (m.get("body") or {}).get("content", "") if isinstance(m.get("body"), dict) else str(m.get("body") or "")},
        "from": {"emailAddress": {"name": m.get("fromName") or "", "address": m.get("from") or ""}},
        "toRecipients": [{"emailAddress": {"name": "", "address": a}} for a in (m.get("to") or [MAILBOX])],
        "ccRecipients": [{"emailAddress": {"name": "", "address": a}} for a in (m.get("cc") or [])],
        "receivedDateTime": received,
        "sentDateTime": received if folder == "sentitems" else m.get("sentDateTime"),
        "isDraft": False, "isRead": False, "hasAttachments": bool(m.get("hasAttachments")),
        "parentFolderId": folder,
        "internetMessageHeaders": [{"name": k, "value": v} for k, v in (m.get("headers") or {}).items()],
        "categories": [],
    }
    return msg


@app.get("/v1.0/users/{mailbox}/mailFolders/{folder}/messages/delta")
def delta(mailbox: str, folder: str, request: Request):
    # Graph uses $-prefixed OData query options; read them explicitly (FastAPI params cannot start with $)
    top = int(request.query_params.get("$top") or request.query_params.get("top") or 50)
    skiptoken = request.query_params.get("$skiptoken")
    deltatoken = request.query_params.get("$deltatoken")
    err = _auth(request)
    if err:
        return err
    if STATE.mode == "fail_503":
        return JSONResponse({"error": {"code": "ServiceUnavailable", "message": "simulated 503"}}, status_code=503)
    if STATE.mode == "rate_limit":
        return JSONResponse({"error": {"code": "TooManyRequests"}}, status_code=429, headers={"Retry-After": "1"})
    if folder not in ("inbox", "sentitems"):
        return JSONResponse({"error": {"code": "ErrorInvalidFolder"}}, status_code=404)
    top = max(1, min(top, 200))
    messages = STATE.folders.get(folder, [])
    tok = _unb64(skiptoken) if skiptoken else (_unb64(deltatoken) if deltatoken else None)
    if skiptoken and tok is None:
        return JSONResponse({"error": {"code": "ErrorInvalidRequest", "message": "bad skiptoken"}}, status_code=400)
    if skiptoken:
        if tok.get("gen") != STATE.gen[folder]:
            return JSONResponse({"error": {"code": "SyncStateNotFound", "message": "delta token expired"}}, status_code=410)
        return _delta_response(request, folder, messages, tok["offset"], top, tok["snap"], tok["gen"])
    if deltatoken:
        if tok is None or tok.get("gen") != STATE.gen[folder]:
            return JSONResponse({"error": {"code": "SyncStateNotFound", "message": "delta token expired"}}, status_code=410)
        start = int(tok.get("snap", 0))
        delta_msgs = messages[start:]
        return _delta_response(request, folder, delta_msgs, 0, top, len(messages), STATE.gen[folder])
    # initial full sync snapshot
    snap = len(messages)
    return _delta_response(request, folder, messages[:], 0, top, snap, STATE.gen[folder])


@app.post("/v1.0/users/{mailbox}/messages")
async def create_draft(mailbox: str, request: Request):
    err = _auth(request)
    if err:
        return err
    if STATE.mode == "rate_limit":
        return JSONResponse({"error": {"code": "TooManyRequests"}}, status_code=429, headers={"Retry-After": "1"})
    body = await request.json()
    STATE.calls.append({"path": "create_draft", "at": _iso(), "subject": body.get("subject")})
    draft_id = "dr_" + secrets.token_hex(8)
    headers = body.get("internetMessageHeaders") or []
    op_key = next((h.get("value") for h in headers if h.get("name", "").lower() == "x-trade-operation-id"), None)
    msg = normalize_message({
        "id": draft_id, "subject": body.get("subject", ""), "body": body.get("body", {}),
        "from": MAILBOX, "to": [r["emailAddress"]["address"] for r in body.get("toRecipients", [])],
        "cc": [r["emailAddress"]["address"] for r in body.get("ccRecipients", [])],
        "headers": {h["name"]: h["value"] for h in headers},
        "conversationId": "conv_" + draft_id[-8:],
    }, "drafts")
    msg["isDraft"] = True
    STATE.drafts[draft_id] = msg
    STATE.folders["drafts"].append(msg)
    return JSONResponse(msg, status_code=201)


@app.get("/v1.0/users/{mailbox}/messages/{message_id}")
def get_message(mailbox: str, message_id: str, request: Request):
    err = _auth(request)
    if err:
        return err
    for folder in ("inbox", "sentitems", "drafts"):
        for m in STATE.folders[folder]:
            if m["id"] == message_id:
                return m
    return JSONResponse({"error": {"code": "ErrorItemNotFound"}}, status_code=404)


@app.post("/v1.0/users/{mailbox}/messages/{message_id}/send")
def send_message(mailbox: str, message_id: str, request: Request):
    """Mirrors Graph sendMail: 202 Accepted carries no delivery guarantee and no idempotency key."""
    err = _auth(request)
    if err:
        return err
    STATE.calls.append({"path": "send", "id": message_id, "at": _iso()})
    if STATE.mode == "fail_503":
        return JSONResponse({"error": {"code": "ServiceUnavailable", "message": "simulated 503"}}, status_code=503)
    draft = STATE.drafts.get(message_id)
    if draft is None:
        return JSONResponse({"error": {"code": "ErrorItemNotFound"}}, status_code=404)
    if any(s["draft_id"] == message_id for s in STATE.submissions):
        return JSONResponse({"error": {"code": "ErrorInvalidOperation", "message": "already sent"}}, status_code=409)
    now = _iso()
    sent = dict(draft)
    sent["isDraft"] = False
    sent["sentDateTime"] = now
    sent["receivedDateTime"] = now
    sent["parentFolderId"] = "sentitems"
    STATE.folders["drafts"] = [m for m in STATE.folders["drafts"] if m["id"] != message_id]
    if not STATE.suppress_sent_copy:
        STATE.folders["sentitems"].append(sent)
    STATE.submissions.append({"draft_id": message_id, "operation_key": next(
        (h["value"] for h in draft.get("internetMessageHeaders", []) if h["name"].lower() == "x-trade-operation-id"), None),
        "internet_message_id": draft["internetMessageId"], "sent_at": now, "provider_ref": message_id,
        "at": time.time()})
    return JSONResponse({}, status_code=202)


def _filter_messages(messages: list[dict], filter_expr: str | None) -> list[dict]:
    if not filter_expr:
        return list(messages)
    out = []
    m1 = re.search(r"internetMessageId\s+eq\s+'([^']+)'", filter_expr)
    m2 = re.search(r"name\s+eq\s+'([^']+)'\s+and\s+h/value\s+eq\s+'([^']+)'", filter_expr)
    for msg in messages:
        if m1 and msg.get("internetMessageId") == m1.group(1):
            out.append(msg)
            continue
        if m2:
            name, value = m2.group(1).lower(), m2.group(2)
            if any(h["name"].lower() == name and h["value"] == value for h in msg.get("internetMessageHeaders", [])):
                out.append(msg)
    return out


@app.get("/v1.0/users/{mailbox}/mailFolders/{folder}/messages")
def list_messages(mailbox: str, folder: str, request: Request):
    filter = request.query_params.get("$filter") or request.query_params.get("filter")
    top = int(request.query_params.get("$top") or 50)
    err = _auth(request)
    if err:
        return err
    if folder not in STATE.folders:
        return JSONResponse({"error": {"code": "ErrorInvalidFolder"}}, status_code=404)
    messages = _filter_messages(STATE.folders[folder], filter)
    messages = [m for m in messages if m["id"] not in STATE.hidden_in_sent]
    return {"value": messages[:max(1, min(top, 100))], "@odata.count": len(messages)}


@app.get("/v1.0/users/{mailbox}/mailFolders/{folder}/messages/{message_id}")
def get_folder_message(mailbox: str, folder: str, message_id: str, request: Request):
    err = _auth(request)
    if err:
        return err
    for m in STATE.folders.get(folder, []):
        if m["id"] == message_id:
            return m
    return JSONResponse({"error": {"code": "ErrorItemNotFound"}}, status_code=404)

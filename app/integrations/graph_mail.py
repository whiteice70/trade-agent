"""Microsoft Graph mail reference adapter: sync_page / prepare_draft / submit / reconcile / classify_event.

Capability matrix (documented for the reference channel; a real tenant must be validated against it):
  * Query sent items: yes (Sent Items folder + $filter on internetMessageHeaders)
  * Stable IDs: yes (immutable id + internetMessageId; conversationId groups threads)
  * Native idempotency on send: NO - Graph sendMail/send is not idempotent; retry only after evidence
  * Bounce/NDR: delivered as inbox messages (postmaster / multipart report) - parsed, not a delivery API
  * Delivery receipt (DELIVERED): NOT reliably available; default follow-up anchor is verified SENT
  * Webhook: change notifications can wake sync; delta polling is the source of truth

All HTTP calls set trust_env=False so a host-level HTTP(S)_PROXY can never reroute local protocol stubs
or leak bearer tokens to an unrelated proxy.
"""
from __future__ import annotations

import re
import time

import httpx

CAPABILITY_MATRIX = {
    "channel": "microsoft_graph_mail",
    "can_query_sent": True,
    "stable_ids": True,
    "idempotent_send": False,
    "bounce_events": "inbox_ndr_message",
    "delivery_receipt": "not_guaranteed",
    "webhook": "change_notification_wakeup_only",
    "default_followup_anchor": "sent",
}

OPERATION_HEADER = "x-trade-operation-id"


class GraphError(Exception):
    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind  # auth | token_expired | rate_limit | server | timeout | not_found | rejected | bad_request
        self.status = status


class GraphMailClient:
    def __init__(self, base_url: str, token: str, mailbox: str, *, timeout: float = 10.0,
                 page_size: int = 50, transport=None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.mailbox = mailbox
        self.timeout = timeout
        self.page_size = page_size

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json", "Prefer": "odata.maxpagesize=50"}

    def _request(self, method: str, url: str, *, json_body=None, params=None, idempotent_retry: bool = False) -> httpx.Response:
        attempts = 2 if idempotent_retry else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                with httpx.Client(timeout=self.timeout, trust_env=False) as c:
                    r = c.request(method, url, headers=self._headers(), json=json_body, params=params)
            except httpx.TimeoutException as exc:
                last_exc = GraphError("timeout", "graph request timed out")
                if idempotent_retry and attempt + 1 < attempts:
                    time.sleep(0.1)
                    continue
                raise last_exc from exc
            except httpx.HTTPError as exc:
                raise GraphError("server", f"graph transport error: {type(exc).__name__}") from exc
            if r.status_code == 401:
                raise GraphError("auth", "graph authentication failed", 401)
            if r.status_code == 410:
                raise GraphError("token_expired", "delta token expired (SyncStateNotFound)", 410)
            if r.status_code == 429 or r.status_code >= 500:
                if idempotent_retry and attempt + 1 < attempts:
                    delay = 0.2
                    try:
                        delay = min(float(r.headers.get("Retry-After", "0.2")), 1.0)
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(delay or 0.2)
                    continue
                raise GraphError("rate_limit" if r.status_code == 429 else "server",
                                 f"graph HTTP {r.status_code}", r.status_code)
            if r.status_code == 404:
                raise GraphError("not_found", "graph resource not found", 404)
            if r.status_code >= 400:
                raise GraphError("bad_request" if r.status_code < 500 else "server", f"graph HTTP {r.status_code}",
                                 r.status_code)
            return r
        raise last_exc or GraphError("server", "graph request failed")

    # ------------------------------------------------------------------ sync
    def sync_page(self, folder: str, cursor: str | None = None, page_size: int | None = None) -> dict:
        """Fetch one delta page. cursor may be None (initial), a nextLink or a deltaLink."""
        top = page_size or self.page_size
        if cursor:
            url = cursor
            params = None
        else:
            url = f"{self.base_url}/v1.0/users/{self.mailbox}/mailFolders/{folder}/messages/delta"
            params = {"$top": top}
        try:
            r = self._request("GET", url, params=params, idempotent_retry=True)
            body = r.json()
        except GraphError:
            raise
        return {
            "messages": body.get("value") or [],
            "next_link": body.get("@odata.nextLink"),
            "delta_link": body.get("@odata.deltaLink"),
        }

    # ------------------------------------------------------------------ outbound
    def prepare_draft(self, *, to: list[str], cc: list[str] | None, subject: str, body_text: str,
                      operation_key: str, in_reply_to: str | None = None) -> dict:
        payload = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body_text},
            "toRecipients": [{"emailAddress": {"address": a}} for a in to],
            "ccRecipients": [{"emailAddress": {"address": a}} for a in (cc or [])],
            "internetMessageHeaders": [{"name": OPERATION_HEADER, "value": operation_key}],
        }
        if in_reply_to:
            payload["internetMessageHeaders"].append({"name": "In-Reply-To", "value": in_reply_to})
        r = self._request("POST", f"{self.base_url}/v1.0/users/{self.mailbox}/messages", json_body=payload)
        data = r.json()
        return {"draft_id": data["id"], "internet_message_id": data.get("internetMessageId"),
                "conversation_id": data.get("conversationId")}

    def submit(self, draft_id: str) -> dict:
        """Single controlled send call. NEVER retried here: Graph send is not idempotent."""
        try:
            r = self._request("POST", f"{self.base_url}/v1.0/users/{self.mailbox}/messages/{draft_id}/send")
        except GraphError as exc:
            if exc.kind in ("timeout", "server", "rate_limit"):
                raise GraphError("uncertain", f"send outcome unknown: {exc}", exc.status) from exc
            raise
        return {"http_status": r.status_code, "accepted": r.status_code == 202, "provider_ref": draft_id}

    def reconcile(self, operation_key: str, internet_message_id: str | None = None) -> dict:
        """Look for the unique sent copy of this operation. Never sends anything."""
        filt = f"internetMessageHeaders/any(h:h/name eq '{OPERATION_HEADER}' and h/value eq '{operation_key}')"
        r = self._request("GET", f"{self.base_url}/v1.0/users/{self.mailbox}/mailFolders/sentitems/messages",
                          params={"$filter": filt, "$top": 10}, idempotent_retry=True)
        matches = r.json().get("value") or []
        matches = [m for m in matches if any(
            h.get("name", "").lower() == OPERATION_HEADER and h.get("value") == operation_key
            for h in (m.get("internetMessageHeaders") or []))]
        if len(matches) == 1:
            m = matches[0]
            return {"status": "sent_unique", "sent_at": m.get("sentDateTime") or m.get("receivedDateTime"),
                    "provider_ref": m.get("id"), "internet_message_id": m.get("internetMessageId"),
                    "conversation_id": m.get("conversationId")}
        if len(matches) > 1:
            return {"status": "ambiguous", "count": len(matches)}
        return {"status": "not_found", "count": 0}

    # ------------------------------------------------------------------ classification
    def classify_event(self, msg: dict, folder: str) -> tuple[str, str]:
        headers = {h.get("name", "").lower(): (h.get("value") or "") for h in (msg.get("internetMessageHeaders") or [])}
        from_addr = ((msg.get("from") or {}).get("emailAddress") or {}).get("address") or ""
        from_l = from_addr.lower()
        subject = msg.get("subject") or ""
        body = ((msg.get("body") or {}).get("content") or "") if isinstance(msg.get("body"), dict) else ""
        if folder == "sentitems" or from_l == self.mailbox.lower():
            return "own_sent", "from own mailbox or Sent Items"
        if (from_l.startswith("postmaster@") or from_l.startswith("mailer-daemon@")
                or "mail delivery" in from_l or "mailer-daemon" in from_l
                or re.search(r"undeliverable|undelivered|delivery has failed|delivery status notification|"
                             r"failure notice|returned mail|退信|发送失败", subject + " " + body[:400], re.I)):
            return "bounce", f"NDR detected from {from_addr or 'unknown'}"
        auto_header = " ".join([headers.get("auto-submitted", ""), headers.get("x-autoreply", ""),
                                headers.get("x-autorespond", ""), headers.get("precedence", "")]).lower()
        if "auto-replied" in auto_header or "auto_reply" in auto_header or "autoreply" in auto_header or \
                "auto_reply" in auto_header or "auto-replied" in auto_header or \
                re.search(r"out of office|automatic reply|auto[- ]?reply|自动回复|休假", subject, re.I):
            return "auto_reply", "auto-submitted header or auto-reply subject"
        if re.match(r"^\s*(fw|fwd|转发)\s*[:：]", subject, re.I):
            return "forward", "forwarded subject prefix"
        return "customer_reply", "direct message from external sender"

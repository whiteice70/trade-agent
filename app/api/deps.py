"""Authentication (demo session tokens) and tenant/permission scoping."""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request
from sqlalchemy.orm import Session

from ..context import AppContext
from ..errors import AuthError, ForbiddenError, NotFoundError
from ..models import (
    AuthSession,
    Confirmation,
    Conversation,
    Decision,
    Draft,
    Handoff,
    KnowledgeDoc,
    Membership,
    Outbox,
    Playbook,
    Quote,
    Tenant,
    User,
)
from ..utils import utcnow

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@dataclass
class AuthCtx:
    user: User
    membership: Membership
    tenant: Tenant
    session: AuthSession
    via_cookie: bool


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def require_demo(request: Request) -> None:
    ctx = get_ctx(request)
    if not ctx.settings.is_demo:
        raise NotFoundError("演示入口在当前环境已禁用")


def authenticate(request: Request) -> AuthCtx:
    ctx = get_ctx(request)
    token = None
    via_cookie = False
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = request.cookies.get("td_session")
        via_cookie = True
    if not token:
        raise AuthError("请先登录演示身份")
    with ctx.db.session() as db:
        sess = db.get(AuthSession, token)
        if sess is None or sess.expires_at <= utcnow():
            raise AuthError("会话已失效，请重新登录")
        user = db.get(User, sess.user_id)
        member = (
            db.query(Membership)
            .filter(Membership.tenant_id == sess.tenant_id, Membership.user_id == sess.user_id, Membership.enabled == True)  # noqa: E712
            .first()
        )
        tenant = db.get(Tenant, sess.tenant_id)
        if user is None or member is None or tenant is None:
            raise AuthError("身份已失效")
        if via_cookie and request.method in UNSAFE_METHODS:
            csrf = request.headers.get("X-CSRF-Token") or ""
            if not csrf or csrf != sess.csrf_token:
                raise ForbiddenError("CSRF 校验失败，请刷新页面后重试", code="CSRF_INVALID", next_action="reload_page")
        return AuthCtx(user=user, membership=member, tenant=tenant, session=sess, via_cookie=via_cookie)


def is_manager(auth: AuthCtx) -> bool:
    return auth.membership.role == "manager"


def require_staff(auth: AuthCtx) -> None:
    if auth.membership.role not in ("salesperson", "manager"):
        raise ForbiddenError("当前身份无权执行该操作", code="ROLE_FORBIDDEN", next_action="none")


def require_manager(auth: AuthCtx) -> None:
    if auth.membership.role != "manager":
        raise ForbiddenError("仅销售经理可执行该操作", code="MANAGER_REQUIRED", next_action="none")


def can_access_conversation(auth: AuthCtx, conv: Conversation) -> bool:
    if auth.membership.role == "manager":
        return True
    if auth.membership.role == "salesperson":
        return conv.owner_id in (None, auth.user.id)
    return False


def get_conv(db: Session, auth: AuthCtx, conv_id: str) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if conv is None or conv.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("会话不存在")
    if not can_access_conversation(auth, conv):
        raise ForbiddenError("当前身份无权查看该会话", code="CONVERSATION_FORBIDDEN", next_action="none")
    return conv


def get_visible_conv_ids(db: Session, auth: AuthCtx) -> list[str]:
    q = db.query(Conversation).filter(Conversation.tenant_id == auth.membership.tenant_id)
    role = auth.membership.role
    if role == "manager":
        convs = q.all()
    elif role == "salesperson":
        convs = q.filter((Conversation.owner_id == auth.user.id) | (Conversation.owner_id.is_(None))).all()
    else:
        convs = []
    return [c.id for c in convs]


def get_quote(db: Session, auth: AuthCtx, quote_id: str) -> Quote:
    q = db.get(Quote, quote_id)
    if q is None or q.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("报价不存在")
    get_conv(db, auth, q.conversation_id)
    return q


def get_draft(db: Session, auth: AuthCtx, draft_id: str) -> Draft:
    d = db.get(Draft, draft_id)
    if d is None or d.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("草稿不存在")
    get_conv(db, auth, d.conversation_id)
    return d


def get_confirmation(db: Session, auth: AuthCtx, conf_id: str) -> Confirmation:
    c = db.get(Confirmation, conf_id)
    if c is None or c.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("确认单不存在")
    get_conv(db, auth, c.conversation_id)
    return c


def get_handoff(db: Session, auth: AuthCtx, handoff_id: str) -> Handoff:
    h = db.get(Handoff, handoff_id)
    if h is None or h.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("交接卡不存在")
    get_conv(db, auth, h.conversation_id)
    return h


def get_outbox(db: Session, auth: AuthCtx, outbox_id: str) -> Outbox:
    o = db.get(Outbox, outbox_id)
    if o is None or o.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("投递记录不存在")
    get_conv(db, auth, o.conversation_id)
    return o


def get_decision(db: Session, auth: AuthCtx, decision_id: str) -> Decision:
    d = db.get(Decision, decision_id)
    if d is None or d.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("决策记录不存在")
    get_conv(db, auth, d.conversation_id)
    return d


def get_knowledge_doc(db: Session, auth: AuthCtx, doc_id: str) -> KnowledgeDoc:
    doc = db.get(KnowledgeDoc, doc_id)
    if doc is None or doc.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("知识文档不存在")
    return doc


def get_playbook(db: Session, auth: AuthCtx, pb_id: str) -> Playbook:
    pb = db.get(Playbook, pb_id)
    if pb is None or pb.tenant_id != auth.membership.tenant_id:
        raise NotFoundError("经验不存在")
    return pb

# -*- coding: utf-8 -*-
"""服务端业务身份与资源授权。

身份只由 HTTP 认证上下文产生，并复制到会话；工具参数不能覆盖它。
Demo Token 仅用于本地演示，生产环境必须设置 DEMO_AUTH_ENABLED=false。
"""
from dataclasses import dataclass, field

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, HTTPBasic, HTTPBasicCredentials

from .config import get_settings

_basic = HTTPBasic(auto_error=False)
_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthContext:
    role: str
    user_id: str
    phone_tail: str = ""
    groups: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_customer(self) -> bool:
        return self.role == "customer"

    def as_dict(self) -> dict:
        return {
            "role": self.role,
            "user_id": self.user_id,
            "phone_tail": self.phone_tail,
            "groups": list(self.groups),
        }

    @classmethod
    def from_dict(cls, value: dict) -> "AuthContext":
        return cls(
            role=value["role"],
            user_id=value["user_id"],
            phone_tail=value.get("phone_tail", ""),
            groups=tuple(value.get("groups", ())),
        )


_DEMO_IDENTITIES = {
    "demo-customer-a": AuthContext("customer", "U10001", phone_tail="3721"),
    "demo-customer-b": AuthContext("customer", "U10002", phone_tail="9084"),
    "demo-staff-a": AuthContext("staff", "agent_a", groups=("after_sales_a",)),
    "demo-staff-b": AuthContext("staff", "agent_b", groups=("after_sales_b",)),
    "demo-admin": AuthContext("admin", "admin"),
}


def identity_from_state(state) -> AuthContext:
    """读取 Agent 启动时注入的身份；缺失时拒绝而不是降级放行。"""
    from agentscope.state import AgentState

    if not isinstance(state, AgentState):
        raise ValueError("缺少可信会话状态")
    raw = state.middle_context.get("_identity")
    if not raw:
        raise PermissionError("会话缺少业务身份，请重新登录")
    return AuthContext.from_dict(raw)


def _staff_accounts():
    for staff_id, account in get_settings().staff_accounts.items():
        if not isinstance(account, dict):
            continue
        token, groups = account.get("token"), account.get("groups")
        if not isinstance(token, str) or not token.strip() or not isinstance(groups, list):
            continue
        valid = tuple(dict.fromkeys(g.strip() for g in groups if isinstance(g, str) and g.strip()))
        if valid:
            yield staff_id, token, valid


async def _authenticate(
    request: Request,
    basic: HTTPBasicCredentials | None = Depends(_basic),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> AuthContext:
    settings = get_settings()
    token = credentials.credentials if credentials else ""
    if basic:
        # 浏览器缓存 Basic 凭证，写请求必须来自获准的页面。
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD"} and origin and origin not in {
            str(request.base_url).rstrip("/"), *settings.allowed_origins,
        }:
            raise HTTPException(status_code=403, detail="来源未获授权")
        token = basic.password
    if settings.demo_auth_enabled and settings.model_provider == "mock" and token in _DEMO_IDENTITIES:
        return _DEMO_IDENTITIES[token]
    if settings.admin_token and token == settings.admin_token:
        return AuthContext("admin", "admin")
    for staff_id, configured, groups in _staff_accounts():
        if token == configured:
            return AuthContext("staff", staff_id, groups=groups)
    if settings.staff_token and token == settings.staff_token:
        return AuthContext("staff", settings.staff_id, groups=settings.staff_groups)
    from .store.mock_store import user_store
    for user_id, configured in settings.customer_tokens.items():
        if token and token == configured:
            user = await user_store.find_by_id(user_id)
            if user:
                return AuthContext("customer", user_id, phone_tail=user["phone_tail"])
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="缺少有效的身份凭证",
        headers={"WWW-Authenticate": 'Basic realm="Customer service"'},
    )


async def require_identity(request: Request, identity: AuthContext = Depends(_authenticate)) -> AuthContext:
    request.state.audit_identity = identity
    return identity


def confirm_write(state, description):
    """确认文本绑定服务端计算的操作明细，模型提供的布尔参数无法代替客户确认。"""
    if state.middle_context.get("_demo") is True:
        return None
    required = f"确认{description}"
    last = next((msg for msg in reversed(state.context) if msg.role == "user"), None)
    if last and (last.get_text_content() or "").strip() == required:
        return None
    return {"success": False, "message": f"请核对操作明细，确认后回复「{required}」"}


def require_customer(identity: AuthContext = Depends(require_identity)) -> AuthContext:
    if not identity.is_customer:
        raise HTTPException(status_code=403, detail="仅客户账号可访问会话与购物功能")
    return identity


def require_staff(identity: AuthContext = Depends(require_identity)) -> AuthContext:
    if identity.role not in {"staff", "admin"}:
        raise HTTPException(status_code=403, detail="需要客服或管理员权限")
    return identity


def require_admin(identity: AuthContext = Depends(require_identity)) -> AuthContext:
    if identity.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return identity


def can_access_ticket(identity: AuthContext, ticket: dict) -> bool:
    if identity.role == "admin":
        return True
    if identity.role == "staff":
        return ticket.get("group") in identity.groups
    return ticket.get("user_id") == identity.user_id


def assignable_ticket_groups() -> list[str]:
    settings = get_settings()
    groups = set(settings.staff_groups) if settings.staff_token else set()
    for _, _, assigned in _staff_accounts():
        groups.update(assigned)
    if settings.demo_auth_enabled and settings.model_provider == "mock":
        groups.update(group for identity in _DEMO_IDENTITIES.values() for group in identity.groups)
    return sorted(groups)


def default_ticket_group() -> str:
    """仅在有效客服组内按配置顺序路由，无法确定时留给管理员。"""
    available = assignable_ticket_groups()
    for group in get_settings().staff_groups:
        if group in available:
            return group
    return available[0] if len(available) == 1 else ""

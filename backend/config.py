# -*- coding: utf-8 -*-
"""全局配置（从 .env / 环境变量加载）。"""
import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT_DIR / ".env"

if ENV_FILE.exists():
    load_dotenv(ENV_FILE)


@dataclass(frozen=True)
class Settings:
    """服务运行配置。"""

    # "dashscope" | "openai" | "mock"
    model_provider: str
    model_name: str
    dashscope_api_key: str | None
    openai_api_key: str | None
    openai_base_url: str | None

    host: str = "0.0.0.0"
    port: int = 8000
    session_ttl_minutes: int = 120
    max_sessions: int = 200
    chat_requests_per_minute: int = 30
    chat_history_days: int = 0
    faq_path: str = field(default="", repr=False)

    # 智能体对外展示名称
    agent_name: str = "小云"
    # 品牌名（会写进系统提示词）
    brand_name: str = "云雀商城"

    # ---- 认证配置 ----
    # 仅本地演示可用；公网部署必须设为 false，并接入真实身份提供方。
    demo_auth_enabled: bool = False
    customer_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    admin_token: str | None = None
    staff_accounts: dict = field(default_factory=dict, repr=False)
    staff_token: str | None = None
    staff_id: str = "staff_local"
    staff_groups: tuple[str, ...] = ("after_sales_a",)
    allowed_origins: tuple[str, ...] = ()
    refund_approval_enabled: bool = False

    # ---- 服务降级配置 ----
    degradation_enabled: bool = True
    fallback_provider: str = "mock"
    fallback_model: str = "offline-mock"
    fallback_timeout_seconds: float = 30.0


def _parse_bool(v: str | None) -> bool:
    if not v:
        return False
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_provider() -> str:
    provider = os.getenv("MODEL_PROVIDER", "").strip().lower()
    if provider in {"dashscope", "openai", "mock"}:
        return provider
    if os.getenv("DASHSCOPE_API_KEY"):
        return "dashscope"
    if os.getenv("OPENAI_API_KEY"):
        return "openai"
    return "mock"


def _resolve_model(provider: str) -> str:
    if provider == "dashscope":
        return os.getenv("DASHSCOPE_MODEL", "qwen-plus")
    if provider == "openai":
        return os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    return "offline-mock"


class ConfigError(ValueError):
    """只含字段名和格式提示，可安全展示给命令行用户。"""


def _parse_env(key, default, convert):
    try:
        return convert(os.getenv(key, str(default)))
    except ValueError:
        raise ConfigError(f"{key} 格式错误") from None


def _nonnegative_int(key, default):
    value = _parse_env(key, default, int)
    if value < 0:
        raise ConfigError(f"{key} 必须是非负整数")
    return value


@lru_cache
def get_settings() -> Settings:
    provider = _resolve_provider()
    return Settings(
        model_provider=provider,
        model_name=_resolve_model(provider),
        dashscope_api_key=os.getenv("DASHSCOPE_API_KEY") or None,
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
        openai_base_url=os.getenv("OPENAI_BASE_URL") or None,
        host=os.getenv("HOST", "0.0.0.0"),
        port=_parse_env("PORT", 8000, int),
        session_ttl_minutes=_parse_env("SESSION_TTL_MINUTES", 120, int),
        max_sessions=_parse_env("MAX_SESSIONS", 200, int),
        chat_requests_per_minute=_nonnegative_int("CHAT_REQUESTS_PER_MINUTE", 30),
        chat_history_days=_nonnegative_int("CHAT_HISTORY_DAYS", 0),
        faq_path=os.getenv("FAQ_PATH", "").strip(),
        agent_name=os.getenv("AGENT_NAME", "小云"),
        brand_name=os.getenv("BRAND_NAME", "云雀商城"),
        demo_auth_enabled=_parse_bool(os.getenv("DEMO_AUTH_ENABLED", "false")),
        customer_tokens=_parse_env("CUSTOMER_TOKENS", "{}", json.loads),
        admin_token=os.getenv("ADMIN_TOKEN") or None,
        staff_accounts=_parse_env("STAFF_ACCOUNTS", "{}", json.loads),
        staff_token=os.getenv("STAFF_TOKEN") or None,
        staff_id=os.getenv("STAFF_ID", "staff_local"),
        staff_groups=tuple(
            group.strip()
            for group in os.getenv("STAFF_GROUPS", "after_sales_a").split(",")
            if group.strip()
        ),
        allowed_origins=tuple(
            origin.strip()
            for origin in os.getenv("ALLOWED_ORIGINS", "").split(",")
            if origin.strip()
        ),
        refund_approval_enabled=_parse_bool(os.getenv("REFUND_APPROVAL_ENABLED", "false")),
        degradation_enabled=_parse_bool(os.getenv("DEGRADATION_ENABLED", "true")),
        fallback_provider=os.getenv("FALLBACK_PROVIDER", "mock").strip().lower(),
        fallback_model=os.getenv("FALLBACK_MODEL", "offline-mock"),
        fallback_timeout_seconds=_parse_env("FALLBACK_TIMEOUT_SECONDS", 30.0, float),
    )

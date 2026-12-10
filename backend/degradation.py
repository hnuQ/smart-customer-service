# -*- coding: utf-8 -*-
"""服务降级包装器：主模型异常时自动降级到备用模型，保证业务可用性。"""
import asyncio
import logging
from typing import Any, AsyncGenerator

from agentscope.message import Msg
from agentscope.model import ChatModelBase, ChatResponse

logger = logging.getLogger(__name__)


class DegradedChatModel(ChatModelBase):
    """服务降级包装模型。

    包装一个主模型和一个降级模型。
    当主模型的 __call__ 协程抛出异常时，自动降级到备用模型。
    对上层（Agent / ChatStreamer）完全透明。
    """

    def __init__(
        self,
        primary: ChatModelBase,
        fallback: ChatModelBase,
        fallback_on_timeout: bool = True,
        fallback_on_api_error: bool = True,
        timeout_seconds: float = 30.0,
    ) -> None:
        # ChatModelBase.__init__ 需要 credential/model/parameters，
        # DegradedChatModel 是包装器，直接从 primary 复制属性。
        super().__init__(
            credential=getattr(primary, "credential", None),
            model=getattr(primary, "model", "degraded-wrapper"),
            parameters=getattr(primary, "parameters", None),
            stream=getattr(primary, "stream", True),
            max_retries=0,  # DegradedChatModel 不重试，自己处理降级
            retry_delay=1.0,
            context_size=getattr(primary, "context_size", 32768),
        )
        self.primary = primary
        self.fallback = fallback
        self.fallback_on_timeout = fallback_on_timeout
        self.fallback_on_api_error = fallback_on_api_error
        self.timeout_seconds = timeout_seconds
        self._degraded_count = 0
        self._total_count = 0

    def __getattr__(self, name: str):
        """将未定义的属性代理到主模型（如 formatter）。"""
        return getattr(self.primary, name)

    @property
    def degraded_rate(self) -> float:
        if self._total_count == 0:
            return 0.0
        return self._degraded_count / self._total_count

    async def __call__(
        self,
        messages: list[Msg] | None = None,
        tools: list[dict] | None = None,
        tool_choice=None,
        **kwargs: Any,
    ):
        """
        协程入口：先尝试主模型，异常时降级到备用模型。
        返回值：ChatResponse 或 AsyncGenerator[ChatResponse, None]
        """
        self._total_count += 1
        try:
            # 带整体超时保护
            coro = self.primary(
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                **kwargs,
            )
            if self.timeout_seconds > 0:
                res = await asyncio.wait_for(coro, timeout=self.timeout_seconds)
            else:
                res = await coro
            return res
        except asyncio.TimeoutError as exc:
            if self.fallback_on_timeout:
                logger.warning(
                    "[Degradation] 主模型超时 (%.1fs)，降级 | error=%s",
                    self.timeout_seconds, exc,
                )
            else:
                raise
        except Exception as exc:
            if self.fallback_on_api_error:
                logger.warning(
                    "[Degradation] 主模型异常，降级 | error=%s", exc,
                )
            else:
                raise

        self._degraded_count += 1
        return await self.fallback(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            **kwargs,
        )

    def __repr__(self) -> str:
        return (
            f"DegradedChatModel(primary={self.primary!r}, "
            f"fallback={self.fallback!r}, "
            f"degraded={self._degraded_count}/{self._total_count})"
        )

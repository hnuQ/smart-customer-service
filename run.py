# -*- coding: utf-8 -*-
"""智能客服系统启动入口。

用法:
    python run.py            # 以 .env / 环境变量中的配置启动服务
    python run.py --port 9000
"""
import argparse
import asyncio
import os
from dataclasses import replace

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="云雀商城智能客服服务")
    parser.add_argument("--host", default=None, help="监听地址")
    parser.add_argument("--port", type=int, default=None, help="监听端口")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--check", action="store_true", help="检查部署配置后退出")
    commands.add_argument("--retention", choices=("preview", "apply"), help="预览或清理过期普通会话")
    args = parser.parse_args()

    from backend.config import ConfigError, get_settings

    try:
        settings = get_settings()
    except ConfigError as exc:
        parser.error(str(exc))
    if args.check:
        from backend.maintenance import deployment_errors
        if args.port is not None:
            settings = replace(settings, port=args.port)
        errors = deployment_errors(settings, requested_provider=os.getenv("MODEL_PROVIDER", ""))
        for error in errors:
            print(f"- {error}")
        if errors:
            raise SystemExit(1)
        print("部署配置检查通过")
        return
    if args.retention:
        from backend.maintenance import prune
        if not settings.chat_history_days:
            print("CHAT_HISTORY_DAYS=0，历史清理已关闭")
            return
        apply = args.retention == "apply"
        count = asyncio.run(prune(settings.chat_history_days, apply=apply))
        print(f"普通会话{'已清理' if apply else '预计清理'} {count} 条")
        return
    uvicorn.run(
        "backend.server:app",
        host=args.host or settings.host,
        port=args.port or settings.port,
    )


if __name__ == "__main__":
    main()

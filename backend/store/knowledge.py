"""管理端与检索工具共用的知识库选择和本地文件校验。"""
import asyncio
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ..config import ROOT_DIR, get_settings
from ..telemetry import operation
from .mock_store import faq_store


class KnowledgeError(ValueError):
    """只提供可公开的错误说明，不回显文件位置和原文。"""


class Entry(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True, str_min_length=1, extra="forbid")

    id: str
    title: str
    content: str
    keywords: list[str] = Field(default_factory=list)
    source: str | None = None


def read_library(filename: str) -> list[dict]:
    path = Path(filename)
    if path.suffix.lower() != ".json" or filename.replace("\\", "/").startswith("//") or "://" in filename:
        raise KnowledgeError("FAQ_PATH 必须指向本地 JSON 文件")
    try:
        rows = json.loads((ROOT_DIR / path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        raise KnowledgeError("FAQ_PATH 文件无法读取或 JSON 格式错误") from None
    if not isinstance(rows, list) or not rows:
        raise KnowledgeError("FAQ_PATH 须包含非空条目数组")
    entries, seen = [], set()
    for index, row in enumerate(rows, 1):
        try:
            entry = Entry.model_validate(row)
        except ValueError:
            raise KnowledgeError(f"FAQ_PATH 第 {index} 条字段无效") from None
        if entry.id in seen:
            raise KnowledgeError(f"FAQ_PATH 第 {index} 条 ID 重复")
        seen.add(entry.id)
        entries.append(entry.model_dump(exclude_none=True))
    return entries


async def active_entries() -> list[dict]:
    filename = get_settings().faq_path
    if not filename:
        return await faq_store.all()
    with operation("json.read", "storage"):
        return await asyncio.to_thread(read_library, filename)

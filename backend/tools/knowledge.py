# -*- coding: utf-8 -*-
"""FAQ 知识库检索工具（本地轻量实现：关键词 + 字符二元组相似度）。

不依赖外部向量库，开箱即用；生产环境可替换为 AgentScope RAG
（Qdrant / Milvus + Embedding 模型）而保持工具签名不变。
"""
import logging
import math
import re
from collections.abc import Awaitable, Callable

from ..config import get_settings
from ..store.knowledge import active_entries


# 检索器只能给当前快照里的条目打分。公开答案与来源一律从快照读取。
Retriever = Callable[[str, list[dict]], Awaitable[dict[int, float]]]
MIN_SCORE = 0.50
AMBIGUITY_GAP = 0.03


def mentions_shipping_cost(text: str) -> bool:
    return bool(re.search(r"运费|邮费|快递费|寄件费|寄送费|配送费|免邮|包邮", "".join(text.split())))


def policy_keyword(question: str) -> str:
    """只归一化政策主题。是否有答案仍由当前知识库决定。"""
    text = "".join(question.split())
    # 同一句可能同时出现退货、运费、快递。先区分退回费用和退款时效。
    if mentions_shipping_cost(text):
        return "退货" if re.search(r"退货|退回|退换|寄回|退件", text) else "运费"
    if re.search(r"退款|退钱|钱退|退回", text) and re.search(
        r"到[账帐]|退款时效|多久|多长时间|什么时候|啥时候|何时|几个?(工作日|小时)|几天(?![都还也]*没发货)|哪天|收到钱", text
    ):
        return "到账"
    if "无理由" in text or re.search(r"退货.{0,6}(规则|政策|条件|期限)", text):
        return "退货"
    if re.search(r"发票|开票|专票|普票|增值税", text):
        return "发票"
    if re.search(r"(改|更换|变更).{0,4}地址|地址.{0,4}(改|更换|变更)", text):
        return "地址"
    if re.search(r"发货|发出|寄出|发件", text) and re.search(
        r"周末|双休|假日|周[六日天]|工作日|几天|多久|几点|哪天|什么时间|什么时候|啥时候|何时|时效|发货时间", text
    ):
        return "发货"
    if "冷链" in text:
        return "快递"
    if re.search(r"快递|物流|承运商|顺丰|中通", text) and re.search(
        r"指定|选择|自选|选(快递|物流|顺丰|中通)|哪家|哪些|哪种|什么快递|什么物流|默认", text
    ):
        return "快递"
    return ""


def _bigrams(text: str) -> set[str]:
    text = "".join(ch for ch in text.lower() if not ch.isspace())
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _score(query: str, entry: dict, topic: str) -> float:
    """计算问题与 FAQ 条目的相关度得分。"""
    query_bg = _bigrams(query)
    if not query_bg:
        return 0.0

    # 主题比单个字面关键词权重高，避免“退回去的邮费”只命中普通运费。
    keywords = {kw.strip() for kw in entry.get("keywords", []) if kw.strip()}
    if len(entry["title"].strip()) > 1:
        keywords.add(entry["title"].strip())
    keyword_hits = sum(1 for kw in keywords if kw in query)
    keyword_score = keyword_hits * 3.0 + (4.0 if topic in keywords else 0.0)

    # 标题 + 内容的二元组 jaccard
    doc_bg = _bigrams(entry.get("title", "") + " " + entry.get("content", ""))
    union = query_bg | doc_bg
    jaccard = len(query_bg & doc_bg) / len(union) if union else 0.0
    raw = keyword_score + jaccard * 4.0
    # 归一化排序分，不是概率。一次明确的关键词命中即可达到最低分。
    return raw / (raw + 3.0)


async def lexical_retriever(question: str, entries: list[dict]) -> dict[int, float]:
    # 内置商城主题映射仅适用于内置库，外部条目自带自己的关键词。
    topic = "" if get_settings().faq_path else policy_keyword(question)
    return {i: _score(question, entry, topic) for i, entry in enumerate(entries)}


retriever: Retriever = lexical_retriever


async def search_faq(question: str) -> dict:
    """在商城知识库中检索常见问题的官方解答（运费、发货时效、退货规则、发票、会员积分、改地址等）。遇到政策性问题时优先使用本工具，禁止凭印象作答。

    Args:
        question: 用户的问题原文或关键描述。
    """
    try:
        entries = await active_entries()
        scores = await retriever(question, [entry.copy() for entry in entries])
        for i, score in scores.items():
            if (type(i) is not int or not 0 <= i < len(entries)
                    or type(score) not in (float, int) or not math.isfinite(score) or not 0 <= score <= 1):
                raise ValueError("检索结果不符合约定")
        ranked = sorted(scores, key=scores.get, reverse=True)
    except Exception as exc:
        logging.getLogger(__name__).warning("知识库检索失败 type=%s", type(exc).__name__)
        return {"found": False, "message": "暂时无法核实这项政策，请稍后重试或回复「转人工」。"}
    if not ranked or scores[ranked[0]] < MIN_SCORE:
        return {"found": False, "message": "没有找到可靠的依据，请补充问题细节或回复「转人工」。"}
    first = ranked[0]
    if len(ranked) > 1:
        gap = scores[first] - scores[ranked[1]]
        if gap < AMBIGUITY_GAP or math.isclose(gap, AMBIGUITY_GAP):
            return {"found": False, "message": "有多条相近的说明，请补充具体情形或回复「转人工」。"}
    entry = entries[first]
    return {"found": True, "results": [{
        "title": entry["title"], "content": entry["content"],
        "source": entry.get("source") or entry["title"], "score": round(scores[first], 4),
    }]}

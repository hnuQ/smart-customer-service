# -*- coding: utf-8 -*-
"""FAQ 知识库检索工具（本地轻量实现：关键词 + 字符二元组相似度）。

不依赖外部向量库，开箱即用；生产环境可替换为 AgentScope RAG
（Qdrant / Milvus + Embedding 模型）而保持工具签名不变。
"""
import re

from ..store.mock_store import faq_store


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
    keywords = {kw for kw in entry.get("keywords", []) if kw.strip()}
    keyword_hits = sum(1 for kw in keywords if kw in query)
    keyword_score = keyword_hits * 3.0 + (4.0 if topic in keywords else 0.0)

    # 标题 + 内容的二元组 jaccard
    doc_bg = _bigrams(entry.get("title", "") + " " + entry.get("content", ""))
    union = query_bg | doc_bg
    jaccard = len(query_bg & doc_bg) / len(union) if union else 0.0
    return keyword_score + jaccard * 4.0


async def search_faq(question: str) -> dict:
    """在商城知识库中检索常见问题的官方解答（运费、发货时效、退货规则、发票、会员积分、改地址等）。遇到政策性问题时优先使用本工具，禁止凭印象作答。

    Args:
        question: 用户的问题原文或关键描述。
    """
    entries = await faq_store.all()
    topic = policy_keyword(question)
    scored = sorted(
        ((entry, _score(question, entry, topic)) for entry in entries),
        key=lambda item: item[1],
        reverse=True,
    )
    hits = [
        {
            "title": entry["title"],
            "content": entry["content"],
            "score": round(score, 4),
        }
        for entry, score in scored
        if score > 0.05
    ][:2]
    if not hits:
        return {
            "found": False,
            "message": "知识库中未检索到相关解答，请考虑转人工或创建工单",
        }
    return {"found": True, "results": hits}

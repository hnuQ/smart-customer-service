"""政策问答与订单、售后操作的路由边界。"""
import pytest

from backend.mock_model import _intent
from backend.store.mock_store import faq_store, order_store, ticket_store
from backend.tools.knowledge import search_faq
from evaluation.scoring import parse_stream
from tests.test_refund_approval import CUSTOMER, client


@pytest.mark.parametrize("question, expected", [
    ("免邮门槛是多少", "faq_shipping_fee"),
    ("寄送费用怎么算", "faq_shipping_fee"),
    ("快递费要几块", "faq_shipping_fee"),
    ("双休日下单啥时候寄出", "faq_delivery_time"),
    ("节假日会发货吗", "faq_delivery_time"),
    ("退回去的邮费谁出", "faq_return_policy"),
    ("我不喜欢，退货要自己付运费吗", "faq_return_policy"),
    ("退货退款几天能到帐", "faq_refund_speed"),
    ("钱退回来得等几天", "faq_refund_speed"),
    ("公司能不能开专票", "faq_invoice"),
    ("开普票需要多久", "faq_invoice"),
    ("一般用哪家物流公司", "faq_express"),
    ("能自己选快递吗", "faq_express"),
    ("不想用默认的承运商，可以指定吗", "faq_express"),
    ("包裹寄出后可以修改收货地址吗", "faq_address"),
    ("商品签收后几天可以无理由退货", "faq_return_policy"),
    ("退货快递费是商家承担还是我承担？", "faq_return_policy"),
    ("我申请退款之后钱什么时候能退回来", "faq_refund_speed"),
    ("请问寄件费用是多少", "faq_shipping_fee"),
    ("可以选顺丰吗", "faq_express"),
    ("免 邮 门槛", "faq_shipping_fee"),
    ("P1002 包邮吗？", "faq_shipping_fee"),
    ("申请退款几天到账", "faq_refund_speed"),
    ("申请退货邮费谁出", "faq_return_policy"),
    ("申请退货的运费太贵了", "faq_return_policy"),
    ("申请退款多长时间能收到钱", "faq_refund_speed"),
    ("能不能选中通快递？", "faq_express"),
])
async def test_policy_paraphrases(question, expected):
    assert _intent(question) == "faq"
    result = await search_faq(question)
    entry = await faq_store.find_by_id(expected)
    assert result["found"]
    assert result["results"][0]["title"] == entry["title"]
    assert result["results"][0]["content"] == entry["content"]


@pytest.mark.parametrize("question, intent", [
    ("查一下 SO20260810001 的快递公司", "logistics"),
    ("我的快递到哪了？", "logistics"),
    ("那物流呢", "logistics"),
    ("SO20260810001 发货了吗", "logistics"),
    ("帮我取消订单 SO20260812003", "cancel"),
    ("我想把 SO20260812003 这个订单退了", "refund"),
    ("帮我退货，商品坏了", "refund"),
    ("我要申请七天无理由退货", "refund"),
    ("帮我退货，运费太贵了", "refund"),
    ("运费太贵了，帮我退货", "refund"),
    ("帮我退货，等了几天还没发货", "refund"),
    ("我要退款，等了几天都没发货", "refund"),
    ("取消这单，邮费太贵了", "cancel"),
    ("请推荐包邮的耳机", "shop"),
    ("SO20260812003 可以退货吗？", "refund_inquiry"),
    ("我要转人工问一下运费", "human"),
    ("我要投诉快递费太高", "complaint"),
    ("尾号3721，按购物车下单，地址用发票路8号", "checkout"),
    ("尾号3721，按购物车下单，地址用免邮街9号", "checkout"),
    ("支付订单 SO20260816006", "pay"),
    ("尾号3721，查我的会员积分", "profile"),
    ("能帮忙订火车票吗", "fallback"),
])
def test_policy_routing_preserves_personal_requests(question, intent):
    assert _intent(question) == intent


async def test_policy_does_not_reuse_previous_order_or_trigger_writes():
    async with client() as api:
        sid = (await api.post("/api/sessions", headers=CUSTOMER)).json()["session_id"]

        async def send(text):
            response = await api.post("/api/chat", headers=CUSTOMER, json={"session_id": sid, "message": text})
            response.raise_for_status()
            return parse_stream(response.text, sid)

        original = await order_store.all()
        tickets = await ticket_store.all()
        assert (await send("查一下订单 SO20260812003")).tools == ["query_order"]
        for question, fact in [
            ("退货运费谁承担", "商家承担"),
            ("退款多久到账？", "1-3 个工作日"),
            ("申请退款几天到账", "1-3 个工作日"),
            ("申请退款后几天能收到钱", "1-3 个工作日"),
            ("申请退款之后要几个工作日", "1-3 个工作日"),
            ("申请退货邮费谁出", "商家承担"),
            ("申请退货运费多少钱", "商家承担"),
            ("申请退货运费由哪方承担", "商家承担"),
            ("申请退货的运费", "商家承担"),
            ("申请退货，运费谁出", "商家承担"),
            ("申请退货要不要自己掏邮费", "商家承担"),
            ("能指定快递吗？", "不支持指定快递"),
            ("周末下单什么时候发货？", "工作日"),
        ]:
            reply = await send(question)
            assert reply.tools == ["search_faq"]
            assert fact in reply.text
        assert await order_store.all() == original
        assert await ticket_store.all() == tickets


async def test_retrieval_uses_live_entries_and_preserves_empty_results(monkeypatch):
    async def entries():
        return [
            {"title": "运输", "keywords": ["快递"], "content": "未指定承运商"},
            {"title": "新运价", "keywords": ["运费"], "content": "按重量计价"},
        ]

    monkeypatch.setattr(faq_store, "all", entries)
    result = await search_faq("快递费怎么算？")
    assert result["results"][0]["content"] == "按重量计价"
    assert not (await search_faq("火星旅行"))["found"]
    assert not (await search_faq("  "))["found"]

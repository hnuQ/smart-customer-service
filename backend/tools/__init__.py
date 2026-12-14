# -*- coding: utf-8 -*-
"""客服业务工具集。"""
from agentscope.tool import FunctionTool, Toolkit

from ..telemetry import traced_tool
from ..operations import audited_write
from .knowledge import search_faq
from .orders import list_recent_orders, query_order, track_logistics
from .refunds import apply_refund, cancel_order, check_refund_policy
from .support import create_ticket, query_user_profile, transfer_to_human
from .shop import (
    add_to_cart,
    list_products,
    pay_order,
    place_order,
    query_product,
    update_cart_item,
    view_cart,
)


READ_TOOLS = (query_order, list_recent_orders, track_logistics, query_user_profile,
              search_faq, list_products, query_product, view_cart)
WRITE_TOOLS = (check_refund_policy, apply_refund, cancel_order, create_ticket, transfer_to_human,
               add_to_cart, update_cart_item, place_order, pay_order)
TOOL_NAMES = frozenset(fn.__name__ for fn in (*READ_TOOLS, *WRITE_TOOLS))


def build_toolkit() -> Toolkit:
    public_reads = {search_faq, list_products, query_product}
    return Toolkit(tools=[
        *(FunctionTool(traced_tool(fn), is_read_only=True, is_state_injected=fn not in public_reads)
          for fn in READ_TOOLS),
        *(FunctionTool(traced_tool(audited_write(fn)), is_read_only=False, is_state_injected=True, is_concurrency_safe=False)
          for fn in WRITE_TOOLS),
    ])

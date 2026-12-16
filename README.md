# 云雀商城 toC 智能客服系统

基于 [AgentScope 2.0](https://github.com/agentscope-ai/agentscope) 的商城客服系统，通过 SSE 展示回复增量、工具状态和人工接管进度。

> 本机离线演示无需模型 API Key。请先按[快速开始](#快速开始)启用演示身份，默认关闭。

---

## 功能特性

- **售前 / 售中 / 售后全流程客服**：浏览商品、查询详情、加购物车、查看购物车、下单、支付，以及查订单、查物流、查用户会员（积分 / 优惠券 / 会员等级）、FAQ 政策问答、申请退款退货、取消订单、创建售后工单、转人工，形成「逛 → 买 → 支付 → 售后」电商闭环。
- **真实工具调用**：涉及订单 / 物流 / 退款 / 用户信息时，智能体强制调用查询类工具（`is_read_only=True`），不编造数据；写操作（退款 / 取消 / 建工单）需向用户说明并征得同意。
- **数据落地**：订单、购物车、工单、退款审批、会话与审计使用 SQLite，商品、用户与 FAQ 使用 JSON。
- **三档模型**：`dashscope`（通义千问）/ `openai`（任意 OpenAI 兼容端点）/ `mock`（内置离线规则模型）。
- **多会话隔离**：每会话持有独立 Agent，上下文保存在 `AgentState.context`，含 LRU 淘汰与闲置回收。
- **管理后台**：客服按组处理工单，管理员可查看全局会话、维护知识库和商品、审批退款。
- **流式体验**：聊天页展示回复和工具状态，人工接管后同步客服消息。
- **调试平台（Fire Trace）**：管理员可通过调用树、火焰图和瀑布图查看耗时与状态。

## 演示场景

| 你想做什么 | 直接对机器人说 |
| --- | --- |
| 浏览商品 / 推荐 | 「想买个降噪耳机，推荐一下」 |
| 加购物车 | 「手机号后四位 3721，把 P1002 加进购物车」 |
| 看购物车 | 「手机号后四位 3721，看看我的购物车」 |
| 下单 | 「手机号后四位 3721，按购物车下单，地址用文三路 199 号」 |
| 支付 | 「支付订单 SO20260816006」 |
| 查物流 | 「帮我查一下订单 SO20260810001 的物流」 |
| 按手机号定位订单 | 「手机号后四位 3721，看下我最近的订单」 |
| 查会员 / 积分 / 优惠券 | 「我是黄金会员，有什么权益？」或「看看我的积分和优惠券」 |
| 政策问答 | 「退货规则是什么？」「运费怎么算？」「发票怎么开？」 |
| 申请退款 | 「我想把 SO20260812003 这个订单退了」 |
| 取消订单 | 「取消订单 SO20260816007」 |
| 转人工 | 「我要转人工客服」 |

以上订单示例使用客户 A（`demo-customer-a`，尾号 `3721`）。首次导入时，`SO20260810001` 可查物流，`SO20260812003` 可申请退款。支付与取消各用一笔待付款订单，操作后状态会改变。

已有 SQLite 数据库不会再次导入种子订单。若找不到示例订单或已操作过，请先加购并下单，将支付或取消示例中的订单号换成新订单号。下单时请在消息末尾用“地址用”或“送到”注明完整地址。非演示模式下，请核对下单、模拟支付或取消的明细，再原样回复提示中的确认文本。

## 快速开始

### 1. 创建虚拟环境并安装依赖

回归环境使用 Windows、Python 3.13.5 和 Node.js 24.11.0。以下激活命令按操作系统二选一。

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

python -m pip install -r requirements.txt -c requirements-test.lock
```

### 2. 配置身份和模型

首次使用时将 `.env.example` 复制为 `.env`，保留已有的本机配置。本机演示设置以下三项。

```dotenv
HOST=127.0.0.1
MODEL_PROVIDER=mock
DEMO_AUTH_ENABLED=true
```

浏览器使用 HTTP Basic，用户名可填角色名，密码填对应令牌。不同角色请用不同浏览器配置文件，以免复用登录信息。API 也支持 `Authorization: Bearer <令牌>`。

| 入口 | 本机演示密码 | 可用范围 |
| --- | --- | --- |
| `/chat` | `demo-customer-a` 或 `demo-customer-b` | 分别对应 U10001、U10002，仅访问自己的会话和业务数据 |
| `/admin` | `demo-staff-a` 或 `demo-staff-b` | 分别处理 after_sales_a、after_sales_b 组工单 |
| `/admin`、`/debug` | `demo-admin` | 全局管理、退款审批和 Fire Trace |

非演示环境保持 `DEMO_AUTH_ENABLED=false`。在 `.env` 中为各身份设置互不重复的随机令牌，以下仅示意格式。客户 ID 须对应已有用户。

```dotenv
CUSTOMER_TOKENS='{"U10001":"<客户令牌>"}'
STAFF_ACCOUNTS='{"alice":{"token":"<客服令牌>","groups":["returns"]}}'
STAFF_GROUPS=returns
ADMIN_TOKEN=<管理员令牌>
```

使用真实模型时按需填写以下配置，演示令牌仅在 mock 模式下生效。

```ini
# ===== 主模型配置 =====
# 方式一：通义千问（DashScope，推荐中文客服场景）
DASHSCOPE_API_KEY=sk-xxxx
DASHSCOPE_MODEL=qwen-plus

# 方式二：OpenAI / 任意 OpenAI 兼容端点（通过 base_url 指向自建网关）
OPENAI_API_KEY=sk-xxxx
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-4o-mini

MODEL_PROVIDER=dashscope   # dashscope / openai / mock，缺省时自动判断

# ===== 服务降级配置 =====
# 主模型超时/异常时自动降级到备用模型，保证业务不中断
DEGRADATION_ENABLED=true       # true=启用自动降级（默认）
FALLBACK_PROVIDER=mock          # 降级模型：mock（离线）/ dashscope / openai
FALLBACK_MODEL=offline-mock     # 降级模型名称
FALLBACK_TIMEOUT_SECONDS=30     # 主模型超时阈值（秒）
```

不填 `MODEL_PROVIDER` 时的自动判断：有 `DASHSCOPE_API_KEY` 用 dashscope，否则有 `OPENAI_API_KEY` 用 openai，都没有则回退 mock。

### 3. 启动服务

```bash
python run.py --host 127.0.0.1
python run.py --port 9000        # 自定义端口
```

启动后打开 `http://127.0.0.1:8000` 即可使用前端。健康检查：`GET /api/health`。

## AgentScope 2.0 架构映射

| AgentScope 2.0 概念 | 本项目实现 | 说明 |
| --- | --- | --- |
| `Agent` | `backend/agent_factory.py` | 每个会话一个 Agent，驱动推理-行动循环；`system_prompt`、`model`、`toolkit`、`state` 注入 |
| `ChatModelBase` | `backend/models.py`、`backend/mock_model.py` | 三档模型统一实现 `ChatModelBase` 契约；离线模型产出 `is_last=False` 增量块，由框架自动累积补发 `is_last=True` |
| `FunctionTool` / `Toolkit` | `backend/tools/` | 通过标准 docstring `Args:` 段自动解析工具 schema；`is_read_only` 标记只读查询工具 |
| `AgentState` | `backend/session_manager.py` | 每会话独立上下文，身份由服务端注入 |
| 事件流 | `backend/service.py` | 将允许公开的事件字段转换为 SSE |
| RAG 知识库 | `backend/tools/knowledge.py` | 内置 FAQ 或自选本地 JSON，支持替换检索器、标注来源、低分拒答和歧义澄清 |

## 推理步骤图解

以下是一次调用业务工具的典型路径。已转人工的会话由接管流程处理。

```mermaid
flowchart TD
    A["POST /api/chat"] --> B["Agent"]
    B --> C["工具调用"]
    C --> D["存储操作"]
    D --> B
    B --> E["SSE 回复与工具状态"]
    A -.-> F["标准 Span → Fire Trace"]
```

- **Span** 记录请求、Agent、工具和存储操作的层级、状态与耗时。
- **event**（瞬时打点）：如 `reply_end`，画在瀑布时间线上。
- 一轮对话可能包含多次「思考 → 工具」循环（例如「查订单 → 退款」为两轮循环）。

## 项目结构

```
.
├── backend/
│   ├── agent_factory.py     # Agent / Toolkit / State 编排
│   ├── models.py            # 模型工厂（dashscope / openai / mock）
│   ├── mock_model.py        # 离线规则模型（驱动完整 ReAct + 工具链路，多轮追问实体继承）
│   ├── prompts.py           # 系统提示词 + 快捷问题
│   ├── service.py           # 事件流 → SSE 翻译、历史重建、Trace 埋点
│   ├── tracing.py           # 推理链路追踪（Span/Trace、火焰图聚合）
│   ├── debug.py             # 调试平台 API 路由（/api/debug/*）
│   ├── server.py            # FastAPI：REST + SSE + 静态前端
│   ├── session_manager.py   # 多会话管理（LRU + 闲置 GC）
│   ├── schemas.py           # Pydantic 接口模型
│   ├── config.py            # .env 配置加载
│   ├── tools/               # 17 个业务工具（含购物：商品/购物车/下单/支付）
│   ├── store/               # SQLite 事务、人工接管及 JSON 仓库
│   └── data/                # JSON 种子与运行时 business.sqlite3
├── web/                     # 前端：聊天页（index.html / app.js / style.css）、
│   │                        # 管理后台（admin.html / admin.js / admin.css）、
│   │                        # 调试平台（debug.html / debug.js / debug.css）
├── backend/admin.py           # 管理后台 API 路由（/api/admin/*）
├── tests/test_flow.py       # 端到端流程 + HTTP/SSE/调试 API 冒烟测试
├── run.py                   # 启动入口
└── requirements.txt
```

## 管理后台

C 端聊天页之外，还提供一个面向运营 / 人工客服的管理后台，地址 `http://127.0.0.1:8000/admin`（聊天页底部有入口，后台左侧可返回聊天页）。

- **客服**可查看本组工单，认领、回复和关闭人工会话。只有当前接管人能回复和关闭。
- **管理员**可查看全局会话、订单与用户，维护 FAQ 和商品，为未分组的普通工单分配有效组。分组不会补写客户归属。
- **路由**对普通、转人工和退款工单生效。按 `STAFF_GROUPS` 顺序选择首个有效组，默认优先 `after_sales_a`。未命中且仅有一个有效组时使用该组，否则保留为空，由管理员处理。人工工单需直接认领。既有工单不自动改组。
- **组权限**来自 `STAFF_ACCOUNTS` 的账号组。兼容单账号模式下，设置 `STAFF_TOKEN` 会把 `STAFF_GROUPS` 中的所有组授予该账号。只用多账号模式时请留空 `STAFF_TOKEN`。
- **退款审批**默认关闭。设置 `REFUND_APPROVAL_ENABLED=true` 后由管理员在工单中心审批，等待期为 24 小时，访问时检查过期。通过后创建退款工单，同一操作重试返回原工单，不执行真实打款。

普通会话和人工接管记录都保存在 `backend/data/business.sqlite3`。同机多个进程须共享该目录。内存淘汰不删除历史。客户可在聊天页查看本人的退款审批和工单编号，或发送“查询退款审批进度”。

## 调试平台（Fire Trace）

管理员访问 `http://127.0.0.1:8000/debug`。Fire Trace 使用进程内 `TraceStore`。如需导出标准 Span，将 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 设为完整的 OTLP HTTP 地址（含 `/v1/traces`）。

- **推理总览**：查看成功率、耗时、首个增量延迟和工具耗时榜。
- **Trace 列表**：选择一次请求查看详情。
- **调用树**：展示层级、耗时与状态，不展示消息正文、思维链、工具参数或原始结果。
- **火焰图**：单条 trace 的火焰图，或把最近 N 条按 `(kind, name)` 路径聚合成一张全局火焰图，条宽即耗时占比。
- **瀑布时间线**：span 甘特条 + `reply_end` 等瞬时事件打点，直观看到 TTFT 与各工具耗时在整轮中的位置。

调试 API 由 `backend/debug.py` 提供，前缀 `/api/debug`：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/debug/summary` | 汇总统计（总数 / 成功率 / 平均耗时 / 工具耗时榜） |
| `GET` | `/api/debug/traces` | trace 列表（`limit` / `q` / `session_id`） |
| `GET` | `/api/debug/traces/{id}` | 单条 trace 完整 span / event 明细 |
| `GET` | `/api/debug/flamegraph` | 火焰图数据；带 `trace_id` 为单条，否则聚合最近 `limit` 条 |
| `GET` | `/api/debug/latest` | 最新一条 trace 明细 |
| `POST` | `/api/debug/clear` | 清空全部 trace |

## API 说明

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/health` | 健康检查，返回当前 provider / model |
| `GET` | `/api/config` | 前端初始化配置（智能体名、品牌名、快捷问题等） |
| `POST` | `/api/sessions` | 创建会话，返回 `session_id` |
| `GET` | `/api/sessions` | 列出会话（含消息数、预览、是否已转人工） |
| `GET` | `/api/sessions/{id}/history` | 本人会话的可见历史 |
| `GET` | `/api/sessions/{id}/events` | 人工会话更新流，可传 `after` 续接 |
| `GET` | `/api/tickets/{id}` | 本人工单 |
| `GET` | `/api/refund-approvals/{id}` | 本人退款审批进度 |
| `GET` | `/api/refund-approvals` | 本人的退款审批列表 |
| `GET` | `/api/admin/audit?limit=50` | 仅管理员，按写入倒序读取最近 1～200 条操作记录 |
| `POST` | `/api/admin/refund-approvals/{id}` | 管理员审批 |
| `POST` | `/api/admin/tickets/{id}/handoff` | 查看、认领、回复或结束人工会话 |
| `POST` | `/api/chat` | 发送消息，返回 SSE 事件流 |
| `GET` | `/api/admin/stats` | 后台概览统计 |
| `GET` | `/api/admin/sessions` | 后台：会话监控，含 `/sessions/{id}/history` |
| `GET` / `PATCH` | `/api/admin/tickets`、`/tickets/{id}` | 后台：工单查看与处理 |
| `GET` / `POST` | `/api/admin/faq` | 后台：FAQ 查看与新增 |
| `PUT` / `DELETE` | `/api/admin/faq/{id}` | 后台：FAQ 编辑 / 删除 |
| `GET` | `/api/admin/orders`、`/api/admin/users` | 后台：订单 / 用户概览 |
| `GET` / `POST` | `/api/admin/products` | 后台：商品查看与新增 |
| `PUT` / `DELETE` | `/api/admin/products/{sku}` | 后台：商品编辑 / 删除 |
| `GET` | `/admin` | 管理后台前端页面 |
| `GET` | `/debug` | 调试平台前端页面 |
| `GET` / `POST` | `/api/debug/*` | 调试平台数据接口，见 [调试平台（Fire Trace）](#调试平台fire-trace) |

`POST /api/chat` 请求体：

```json
{ "session_id": "sess_xxxx", "message": "帮我查订单 SO20260810001 的物流" }
```

SSE 事件（`event:` + `data:` JSON）：

- `meta`：会话 / 智能体元信息
- `delta`：回复文本增量
- `tool_call` / `tool_result`：调用 ID、工具名，结果事件另含状态
- `handoff`：人工接管状态及可见消息
- `done` / `error` / `confirm_required`：结束、错误或确认提示

## 测试

```bash
python -m pip check
python -m pytest -q
node --test tests/*.js
```

PR 自动回归在 Windows 上使用上述版本和 `requirements-test.lock` 约束。后端使用 mock 模型和临时数据目录，覆盖身份隔离、分组、接管、审批、并发重试、回滚与追踪。前端测试无需安装 npm 包。

## 接入真实中台

订单、购物车和工单的 JSON 仅在对应集合首次初始化时导入。接入中台时需同时核对 `backend/store/mock_store.py`、`business_db.py` 和 `handoff.py`，保留归属校验、事务边界与幂等约束。

## 切换 RAG 知识库

默认从 `backend/data/faq.json` 读取，管理员可通过后台编辑。要换库，把已审核、可向客户公开的内容保存为 UTF-8 JSON 文件。请放在 Web 静态目录之外，不要提交企业内部资料或客户数据。最小示例为

```json
[
  {
    "id": "pickup",
    "title": "自提点营业时间",
    "keywords": ["自提", "取货码"],
    "content": "持取货码，周一到周五可自提。",
    "source": "门店手册第 3 节"
  }
]
```

1. 在 `.env` 设置 `FAQ_PATH=knowledge/store.json`，路径相对项目根目录，也可用本机绝对路径。重启后，通过后台 FAQ 页核对只读条目，发送“请问自提点哪天开放？”检查回答与来源。
2. 文件须为非空数组，每条需要唯一的字符串 `id`、非空 `title` 和 `content`。可选 `keywords` 是字符串列表，建议提供常用问法的关键词。`source` 是公开来源说明，省略时使用标题。其他字段会被拒绝。
3. 同路径更新文件后，下次查询会重新读取。建议完整校验后原子替换。文件缺失或无效时，后台提示不可用，检索不会回退到旧库。`python run.py --check` 也会检查指定文件。清空 `FAQ_PATH` 并重启即可恢复内置库。历史回答保留当时的引用。

外部库使用自身的关键词和标题，不继承内置商城的同义词映射。检索分低于 0.50 时提示无法核实，前两名分差不超过 0.03 时请客户补充。客户可回复“转人工”发起接管。离线模型在回答后显示来源，外部模型按系统提示引用。运行 `python -m pytest -q tests/test_knowledge.py` 验证切换和拒答，`python -m evaluation --check` 始终使用内置评测数据。

如需替换排序算法，可在服务启动时把 `backend.tools.knowledge.retriever` 绑定到符合 `Retriever` 类型的异步函数。输入为问题和本次条目列表，返回从零开始的条目下标到 0～1 有限分数的字典，分数越大越相关。新算法需要校准分值，禁止使用其他快照的下标。服务从当前库提取答案和引用，保留 `search_faq(question)` 的调用方式。默认检索在本机完成，未接入外部向量服务。

## 隐私与安全

- 只读查询工具（查订单 / 物流 / 用户 / FAQ）与写操作工具（退款 / 取消 / 建工单 / 转人工）分离。
- 仅 mock 演示模式使用 `PermissionMode.BYPASS`，其他模式使用 `DONT_ASK` 和明确的工具许可规则。手机号后四位不能替代认证。
- 部署时关闭演示身份，启用 HTTPS，按需设置 `ALLOWED_ORIGINS`。请勿提交 `.env` 或运行时数据库。

## 运行维护

- 上线前运行 `python run.py --check`。命令只检查本地配置和数据目录，不启动服务，不验证模型连通性、反向代理或证书。失败时退出码非零，演示模式不通过部署检查。
- 每位已登录客户的 `POST /api/chat` 和 `POST /api/sessions` 共用最近 60 秒的额度，`CHAT_REQUESTS_PER_MINUTE` 默认 30，设为 0 可关闭。超额返回 429 和 `Retry-After` 秒数。读取历史和审批列表不计入额度。
- 审计记录已认证的写请求和 Agent 写工具调用，包含时间、角色、哈希标识、操作与结果。HTTP 成功表示请求完成，工具结果另行记录。审计不保存请求正文、令牌、工具参数或返回内容。审计写入失败会记录错误，不撤销业务操作。
- `CHAT_HISTORY_DAYS` 默认 0，清理关闭。设置正整数后，运行 `python run.py --retention preview` 只查看预计数量。确认范围并备份数据库后，使用 `python run.py --retention apply` 显式删除超过保留天数未活动的普通会话。执行时重新检查活跃时间，跳过已转人工的会话。订单、工单、审批、幂等回执和审计记录不随普通会话删除。没有自动清理任务。

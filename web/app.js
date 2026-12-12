/* 云雀商城智能客服前端
 * 通过 SSE（POST /api/chat）接收 AgentScope 事件流：
 * delta / tool_call / tool_result / done / error
 */
(function () {
  "use strict";

  const LS_KEY = "yk_cs_session";
  const TOKEN_KEY = "yk_cs_token";
  const state = {
    token: localStorage.getItem(TOKEN_KEY) || "",
    config: null,
    sessionId: null,
    streaming: false,
    ready: false,
    switching: false,
    creating: false,
    sessionRequest: 0,
  };

  const $ = (id) => document.getElementById(id);
  const el = {
    messages: $("messages"),
    input: $("input"),
    sendBtn: $("send-btn"),
    newSession: $("new-session-btn"),
    quick: $("quick-prompts"),
    sessions: $("session-list"),
    agentName: $("agent-name"),
    agentAvatar: $("agent-avatar"),
    modelBadge: $("model-badge"),
    statusDot: $("status-dot"),
    statusText: $("status-text"),
  };

  // 工具名 → 友好展示（图标 + 中文名）
  const TOOL_META = {
    query_order: { icon: "📦", label: "查询订单" },
    list_recent_orders: { icon: "🧾", label: "最近订单" },
    track_logistics: { icon: "🚚", label: "物流跟踪" },
    search_faq: { icon: "📚", label: "知识库检索" },
    list_products: { icon: "🛍️", label: "商品列表" },
    query_product: { icon: "🔍", label: "商品详情" },
    view_cart: { icon: "🛒", label: "查看购物车" },
    add_to_cart: { icon: "➕", label: "加入购物车" },
    update_cart_item: { icon: "✏️", label: "更新购物车" },
    place_order: { icon: "📝", label: "提交订单" },
    pay_order: { icon: "💳", label: "订单支付" },
    query_user_profile: { icon: "👤", label: "查询会员" },
    create_ticket: { icon: "🎫", label: "创建工单" },
    transfer_to_human: { icon: "🙋", label: "转人工客服" },
    check_refund_policy: { icon: "📜", label: "退款政策" },
    apply_refund: { icon: "💰", label: "申请退款" },
    cancel_order: { icon: "🚫", label: "取消订单" },
  };

  function toolMeta(name) {
    return TOOL_META[name] || { icon: "🔧", label: "调用工具" };
  }

  // ---------------- 工具函数 ----------------
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  // 极简 markdown：**加粗** + 换行（其余保持原样）
  function miniMarkdown(text) {
    const esc = escapeHtml(text);
    return esc
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/\n/g, "<br/>");
  }

  function nowTime() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  async function api(url, opts) {
    const headers = new Headers(opts?.headers || {});
    if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
    const res = await fetch(url, { ...opts, headers });
    if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status });
    return res.json();
  }

  // ---------------- 渲染 ----------------
  function setStatus(online, text) {
    el.statusDot.classList.toggle("online", online);
    el.statusText.textContent = text || (online ? "在线" : "连接中…");
  }

  function addBubble(role, text, opts) {
    opts = opts || {};
    const wrap = document.createElement("div");
    wrap.className = `msg ${role}`;
    const avatarTxt = role === "assistant" ? escapeHtml(el.agentAvatar.textContent || "☁") : (role === "staff" ? "客服" : "我");
    wrap.innerHTML = `
      <div class="avatar">${avatarTxt}</div>
      <div class="msg-main">
        <div class="bubble ${opts.extraClass || ""}"></div>
        ${opts.time ? `<div class="time">${escapeHtml(opts.time)}</div>` : ""}
      </div>`;
    wrap.querySelector(".bubble").textContent = text;
    el.messages.appendChild(wrap);
    scrollBottom();
    return wrap.querySelector(".bubble");
  }

  function scrollBottom() {
    el.messages.scrollTop = el.messages.scrollHeight;
  }

  function addSystemLine(text) {
    const line = document.createElement("div");
    line.className = "stream-status";
    line.innerHTML = `<span class="spinner"></span><span>${escapeHtml(text)}</span>`;
    el.messages.appendChild(line);
    scrollBottom();
    return line;
  }

  function addToolCard(slotEl, id, name) {
    const meta = toolMeta(name);
    const card = document.createElement("div");
    card.className = "tool-card";
    card.innerHTML = `
      <div class="head" title="点击查看调用详情">
        <span class="ico">${meta.icon}</span>
        <span class="txt">
          <span class="lb">${escapeHtml(meta.label)}</span>
          <span class="nm">${escapeHtml(name)}</span>
        </span>
        <span class="st doing"><i></i>运行中</span>
        <span class="chev">›</span>
      </div>
      <div class="body">
        <div class="sec-label">调用信息</div>
        <pre class="result">参数与结果对客户不可见</pre>
      </div>`;
    card.querySelector(".head").addEventListener("click", () => {
      card.classList.toggle("open");
      scrollBottom();
    });
    slotEl.main.appendChild(card);
    slotEl.tools = slotEl.tools || {};
    slotEl.tools[id] = card;
    scrollBottom();
    return card;
  }

  function markToolDone(card) {
    const st = card.querySelector(".st");
    st.classList.remove("doing");
    st.classList.add("ok");
    st.textContent = "✓ 已完成";
  }

  function fillToolBody(card) {
    card.querySelector(".result").textContent = "调用已完成，详细数据不对客户展示";
  }

  function createAssistantSlot() {
    const wrap = document.createElement("div");
    wrap.className = "msg assistant";
    const avatarTxt = el.agentAvatar.textContent || "☁";
    wrap.innerHTML = `
      <div class="avatar">${escapeHtml(avatarTxt)}</div>
      <div class="msg-main">
        <div class="bubble"><span class="cursor" id="typing-cursor"></span></div>
        <div class="time" hidden></div>
      </div>`;
    el.messages.appendChild(wrap);
    scrollBottom();
    return {
      main: wrap.querySelector(".msg-main"),
      bubble: wrap.querySelector(".bubble"),
      time: wrap.querySelector(".time"),
      text: "",
      tools: {},
      buf: null,
    };
  }

  function renderBubble(slot) {
    let html = miniMarkdown(slot.text);
    if (state.streaming) html += '<span class="cursor"></span>';
    slot.bubble.innerHTML = html;
    scrollBottom();
  }
  // ---------------- SSE 解析 ----------------
  async function readStream(res, onPart) {
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop();
      for (const part of parts) onPart(part);
    }
    if (buf.trim()) onPart(buf);
  }

  let watch = null;
  let handoff = null;

  function resetHandoff() {
    if (watch) watch.abort();
    watch = null;
    handoff = null;
  }

  function showHandoff(snapshot) {
    if (snapshot.session_id !== state.sessionId || (handoff && handoff.revision > snapshot.revision)) return;
    handoff = snapshot;
    renderHistory(snapshot.messages);
    setStatus(true, snapshot.handoff);
    setSendDisabled(false);
    if (snapshot.handoff === "已结束") {
      if (watch) watch.abort();
    } else if (!watch) {
      watch = new AbortController();
      watchHandoff(snapshot.session_id, watch);
    }
  }

  async function watchHandoff(id, controller) {
    while (!controller.signal.aborted) {
      try {
        const res = await fetch("/api/sessions/" + encodeURIComponent(id) + "/events?after=" + handoff.revision, {
          signal: controller.signal,
          headers: state.token ? {Authorization: "Bearer " + state.token} : {},
        });
        if (!res.ok) {
          if ([401, 403, 404].includes(res.status)) {
            setStatus(false, "人工会话不可用");
            return;
          }
          throw new Error("连接失败");
        }
        await readStream(res, part => {
          if (!controller.signal.aborted) handleSsePart(part, null, null);
        });
      } catch (_) {
        if (!controller.signal.aborted) setStatus(false, "人工会话重连中");
      }
      if (!controller.signal.aborted) await new Promise(resolve => setTimeout(resolve, 1500));
    }
  }

  function send(message) {
    if (!state.ready || state.streaming || state.switching || handoff?.handoff === "已结束") return;
    state.streaming = true;
    setSendDisabled(true);
    el.input.value = "";
    el.input.style.height = "auto";
    addBubble("user", message, { time: nowTime() });
    const slot = createAssistantSlot();
    const statusLine = addSystemLine(handoff ? "正在发送…" : `${state.config.agent_name || "小云"}正在思考…`);

    fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(state.token ? { Authorization: `Bearer ${state.token}` } : {}) },
      body: JSON.stringify({ session_id: state.sessionId, message }),
    })
      .then(async (res) => {
        if (!res.ok || !res.body) throw new Error("请求失败");
        await readStream(res, part => handleSsePart(part, slot, statusLine));
      })
      .catch(() => {
        slot.text += (slot.text ? "\n\n" : "") + "（网络或服务异常，请稍后再试）";
      })
      .finally(() => {
        if (slot.buf) slot.buf.append(slot.text);
        state.streaming = false;
        if (statusLine) statusLine.remove();
        const cursorEl = slot.bubble.querySelector(".cursor");
        if (cursorEl) cursorEl.remove();
        if (slot.time) {
          slot.time.hidden = false;
          slot.time.textContent = nowTime();
        }
        renderBubble(slot);
        setSendDisabled(false);
        refreshSessions();
      });
  }

  function handleSsePart(part, slot, statusLine) {
    const evtLine = /^event: (.+)$/m.exec(part);
    const dataLine = /^data: (.+)$/m.exec(part);
    const event = evtLine ? evtLine[1].trim() : "message";
    if (!dataLine) return;
    let data = {};
    try { data = JSON.parse(dataLine[1]); } catch (_) { return; }

    switch (event) {
      case "handoff":
        showHandoff(data);
        break;
      case "meta":
        if (data.session_id) {
          state.sessionId = data.session_id;
          localStorage.setItem(LS_KEY, state.sessionId);
        }
        if (statusLine) statusLine.remove();
        break;
      case "thinking":
        // 服务端不再返回内部推理文本。
        break;
      case "delta":
        if (data.text) { slot.text += data.text; renderBubble(slot); }
        break;
      case "tool_call":
        if (data.id && data.name) addToolCard(slot, data.id, data.name);
        break;
      case "tool_result":
        if (data.id && slot.tools[data.id]) {
          const card = slot.tools[data.id];
          markToolDone(card);
          fillToolBody(card);
          scrollBottom();
        }
        break;
      case "done":
        break;
      case "error":
        slot.text += (slot.text ? "\n\n" : "") + (data.message || "出错了");
        renderBubble(slot);
        break;
      case "hint":
        break;
      default:
        break;
    }
  }

  function setSendDisabled(v) {
    const disabled = v || state.streaming || state.switching || !state.ready;
    el.sendBtn.disabled = disabled || handoff?.handoff === "已结束";
    el.input.disabled = el.sendBtn.disabled;
    el.newSession.disabled = disabled;
  }

  // ---------------- 会话 ----------------
  async function createSession() {
    const r = await api("/api/sessions", { method: "POST" });
    resetHandoff();
    state.sessionId = r.session_id;
    localStorage.setItem(LS_KEY, r.session_id);
    el.messages.innerHTML = "";
    showEmptyHint();
  }

  async function switchSession(id) {
    const request = ++state.sessionRequest;
    state.switching = true;
    setSendDisabled(true);
    try {
      const r = await api(`/api/sessions/${encodeURIComponent(id)}/history`);
      if (request !== state.sessionRequest) return;
      resetHandoff();
      state.sessionId = id;
      if (r.handoff) showHandoff(r); else renderHistory(r.messages || []);
      localStorage.setItem(LS_KEY, id);
      setStatus(true, handoff?.handoff || "在线");
      refreshSessions();
    } catch (_) {
      if (request === state.sessionRequest) setStatus(false, "会话加载失败，请重试");
    } finally {
      if (request === state.sessionRequest) {
        state.switching = false;
        setSendDisabled(false);
      }
    }
  }

  function showEmptyHint() {
    el.messages.innerHTML = `
      <div class="empty-hint">
        <div class="big">☁️</div>
        您好，我是<b>${escapeHtml(state.config.agent_name || "小云")}</b>，云雀商城智能客服。<br/>
        可以帮您<b>查订单 / 查物流</b>、<b>退款退货</b>、<b>取消订单</b>、<br/>
        解答<b>运费 / 发票 / 会员</b>等问题，或<b>转人工客服</b>。
      </div>`;
  }

  function renderHistory(messages) {
    el.messages.innerHTML = "";
    if (!messages.length) return showEmptyHint();
    for (const m of messages) {
      if (m.role === "staff") {
        addBubble("staff", m.text, {time: m.time});
      } else if (m.role === "user") {
        addBubble("user", m.text);
      } else {
        const slot = createAssistantSlot();
        slot.text = m.text || "";
        renderBubble(slot);
        for (const tc of m.tool_calls || []) {
          const card = addToolCard(slot, tc.id, tc.name);
          markToolDone(card);
          fillToolBody(card);
        }
      }
    }
    scrollBottom();
  }

  async function refreshSessions() {
    try {
      const r = await api("/api/sessions");
      el.sessions.innerHTML = "";
      for (const s of (r.sessions || [])) {
        const it = document.createElement("div");
        it.className = "session-item" + (s.session_id === state.sessionId ? " active" : "");
        const t = s.preview || "(空对话)";
        it.innerHTML = `<span class="t">${escapeHtml(t)}</span><span class="m">${escapeHtml((s.message_count || 0) + " 条消息")}</span>`;
        it.addEventListener("click", () => {
          if (s.session_id !== state.sessionId && !state.streaming && !state.creating) {
            switchSession(s.session_id);
          }
        });
        el.sessions.appendChild(it);
      }
    } catch (_) {}
  }

  // ---------------- 初始化 ----------------
  async function restoreSession(saved) {
    if (!saved) return false;
    try {
      const r = await api(`/api/sessions/${encodeURIComponent(saved)}/history`);
      state.sessionId = saved;
      if (r.handoff) showHandoff(r); else renderHistory(r.messages || []);
      return true;
    } catch (error) {
      if (error.status === 404) return false;
      throw error;
    }
  }

  async function init() {
    setSendDisabled(true);
    try {
      state.config = await api("/api/config");
    } catch (_) {
      setStatus(false, "无法连接后端");
      return;
    }
    el.agentName.textContent = state.config.agent_name;
    el.agentAvatar.textContent = state.config.agent_name[0];
    const providerMap = { dashscope: "通义千问", openai: "OpenAI", mock: "离线演示" };
    el.modelBadge.textContent = `${providerMap[state.config.model_provider] || "AI"} · ${state.config.model_name}`;

    el.quick.innerHTML = "";
    for (const q of state.config.quick_prompts || []) {
      const chip = document.createElement("div");
      chip.className = "chip";
      chip.textContent = q;
      chip.addEventListener("click", () => {
        if (!state.ready || state.switching || state.streaming) return;
        el.input.value = q;
        send(q);
      });
      el.quick.appendChild(chip);
    }

    // 有旧会话时只读取一次历史；失效或首次访问时新建会话。
    try {
      const restored = await restoreSession(localStorage.getItem(LS_KEY));
      if (!restored) await createSession();
    } catch (_) {
      setStatus(false, "会话加载失败，请刷新页面重试");
      return;
    }
    state.ready = true;
    setSendDisabled(false);
    refreshSessions();
    setStatus(true, handoff?.handoff || "在线");

    el.newSession.addEventListener("click", async () => {
      if (!state.ready || state.streaming || state.switching) return;
      state.creating = true;
      state.switching = true;
      setSendDisabled(true);
      try {
        await createSession();
        setStatus(true, handoff?.handoff || "在线");
        await refreshSessions();
      } catch (_) {
        setStatus(false, "新建会话失败，请重试");
      } finally {
        state.creating = false;
        state.switching = false;
        setSendDisabled(false);
      }
    });
    el.sendBtn.addEventListener("click", () => {
      const v = el.input.value.trim();
      if (v) send(v);
    });
    el.input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const v = el.input.value.trim();
        if (v) send(v);
      }
    });
    el.input.addEventListener("input", () => {
      el.input.style.height = "auto";
      el.input.style.height = Math.min(el.input.scrollHeight, 120) + "px";
    });
  }

  init();
})();

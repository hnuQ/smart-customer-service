"use strict";

// 原生前端会话初始化与 SSE 会话 ID 回归测试，不依赖浏览器或第三方包。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { TextEncoder } = require("node:util");

const source = fs.readFileSync(path.join(__dirname, "..", "web", "app.js"), "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));

class FakeElement {
  constructor() {
    this.disabled = false;
    this.textContent = "";
    this.innerHTML = "";
    this.value = "";
    this.style = {};
    this.dataset = {};
    this.children = [];
    this.listeners = {};
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  set innerHTML(value) { this.html = value; this.children = []; }
  get innerHTML() { return this.html; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  appendChild(child) { this.children.push(child); return child; }
  querySelector(selector) {
    if (selector === ".bubble") return this.bubble || (this.bubble = new FakeElement());
    return new FakeElement();
  }
  remove() {}
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function harness({ saved = null, historyStatus = 200, quickPrompts = [], approvals = () => [], limitedPath,
  token = "test-customer-token", snapshot, nextSnapshot, sessions = [], createGate, histories = {}, chatSessionId } = {}) {
  const ids = ["messages", "input", "send-btn", "new-session-btn", "quick-prompts",
    "session-list", "agent-name", "agent-avatar", "model-badge", "status-dot", "status-text",
    "refund-panel", "refund-summary", "refund-list", "refund-refresh", "refund-notice"];
  const elements = Object.fromEntries(ids.map((id) => [id, new FakeElement()]));
  const calls = [];
  let resolveHistory;
  const historyGate = new Promise((resolve) => { resolveHistory = resolve; });
  const storage = new Map(saved ? [["yk_cs_session", saved]] : []);
  if (token) storage.set("yk_cs_token", token);
  const timers = new Set();
  const page = { getElementById: (id) => elements[id], createElement: () => new FakeElement(),
    addEventListener(name, fn) { this[name] = fn; } };
  const context = {
    document: page,
    localStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
    },
    Headers: global.Headers, AbortController,
    setTimeout(fn) { timers.add(fn); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
    TextDecoder,
    fetch: async (url, opts) => {
      calls.push({ url, opts });
      if (url === limitedPath && opts?.method === "POST") {
        return {ok: false, status: 429, headers: new Headers({"Retry-After": "17"})};
      }
      if (url === "/api/refund-approvals") {
        const data = await approvals();
        if (typeof data === "number") return {ok: false, status: data};
        return {ok: true, json: async () => ({approvals: data})};
      }
      if (url === "/api/config") {
        return { ok: true, json: async () => ({ agent_name: "小云", model_provider: "mock", model_name: "离线", quick_prompts: quickPrompts }) };
      }
      if (url === "/api/sessions" && opts?.method === "POST") {
        const id = createGate ? await createGate.promise : "sess_server";
        return { ok: true, json: async () => ({ session_id: id }) };
      }
      if (url === "/api/sessions") {
        return { ok: true, json: async () => ({ sessions }) };
      }
      if (url.includes("/events?")) {
        const bytes = new TextEncoder().encode("event: handoff\ndata: " + JSON.stringify(nextSnapshot) + "\n\n");
        const chunks = [{value: bytes.subarray(0, 20)}, {value: bytes.subarray(20)}, {done: true}];
        return {ok: true, body: {getReader: () => ({read: async () => chunks.shift()})}};
      }
      if (url.endsWith("/history")) {
        if (snapshot) return {ok: true, json: async () => snapshot};
        const id = url.split("/")[3];
        if (histories[id]) {
          const messages = await histories[id].promise;
          return { ok: true, json: async () => ({ messages }) };
        }
        await historyGate;
        return { ok: historyStatus === 200, status: historyStatus, json: async () => ({ messages: [] }) };
      }
      if (url === "/api/chat") {
        const id = chatSessionId || JSON.parse(opts.body).session_id;
        const stream = new TextEncoder().encode(
          `event: meta\ndata: ${JSON.stringify({ session_id: id })}\n\nevent: done\ndata: {}\n\n`,
        );
        const chunks = [{ value: stream, done: false }, { done: true }];
        return { ok: true, body: { getReader: () => ({ read: async () => chunks.shift() }) } };
      }
      throw new Error(`未模拟的请求：${url}`);
    },
  };
  vm.runInNewContext(source, context, { filename: "app.js" });
  return { calls, elements, storage, resolveHistory, timers, page,
    async poll() {
      assert.equal(timers.size, 1);
      const [fn] = timers;
      timers.delete(fn);
      await fn();
      await tick();
    },
  };
}

async function testRateLimitedChatPreservesDraftWithoutResending() {
  const h = harness({limitedPath: "/api/chat"});
  await tick();
  send(h, "提交订单");
  await tick();
  assert.equal(h.elements.input.value, "提交订单");
  const reply = h.elements.messages.children.find(node => node.className === "msg assistant");
  assert.match(reply.bubble.innerHTML, /17 秒/);
  assert.equal(h.calls.filter(c => c.url === "/api/chat").length, 1);
  assert.equal(h.elements.input.disabled, false);
}

async function testRateLimitedSessionShowsRetryDelay() {
  const h = harness({limitedPath: "/api/sessions"});
  await tick();
  assert.match(h.elements["status-text"].textContent, /17 秒/);
  assert.equal(h.elements.input.disabled, true);
}

async function testNoSavedSessionSkipsHistory() {
  const h = harness();
  await tick();
  assert.equal(h.calls.filter((c) => c.url.endsWith("/history")).length, 0);
  assert.equal(h.calls.filter((c) => c.url === "/api/sessions" && c.opts && c.opts.method === "POST").length, 1);
  assert.equal(h.storage.get("yk_cs_session"), "sess_server");
}

async function testSavedSessionLoadsHistoryOnce() {
  const h = harness({ saved: "sess_saved" });
  await tick();
  h.resolveHistory();
  await tick();
  assert.equal(h.calls.filter((c) => c.url === "/api/sessions/sess_saved/history").length, 1);
  assert.equal(h.calls.filter((c) => c.url === "/api/sessions" && c.opts && c.opts.method === "POST").length, 0);
}

async function testInputDisabledUntilSessionReady() {
  const h = harness({ saved: "sess_saved" });
  await tick();
  assert.equal(h.elements.input.disabled, true);
  assert.equal(h.elements["send-btn"].disabled, true);
  h.resolveHistory();
  await tick();
  assert.equal(h.elements.input.disabled, false);
  assert.equal(h.elements["send-btn"].disabled, false);
}

async function testQuickPromptWaitsForSessionReady() {
  const h = harness({ saved: "sess_saved", quickPrompts: ["运费怎么算？"] });
  await tick();
  const chip = h.elements["quick-prompts"].children[0];
  chip.listeners.click();
  assert.equal(h.calls.filter((c) => c.url === "/api/chat").length, 0);

  h.resolveHistory();
  await tick();
  chip.listeners.click();
  assert.equal(h.calls.filter((c) => c.url === "/api/chat").length, 1);
}

async function testSendUsesServerSessionId() {
  const h = harness({ chatSessionId: "sess_replaced" });
  await tick();
  await tick();
  h.elements.input.value = "测试";
  h.elements["send-btn"].listeners.click();
  await tick();
  const chat = h.calls.filter((c) => c.url === "/api/chat");
  assert.equal(chat.length, 1);
  assert.equal(JSON.parse(chat[0].opts.body).session_id, "sess_server");
  assert.equal(h.storage.get("yk_cs_session"), "sess_replaced");
}

function send(h, text) {
  h.elements.input.value = text;
  h.elements["send-btn"].listeners.click();
}

async function testNewSessionBlocksSendingUntilCreated() {
  const createGate = deferred();
  const h = harness({ saved: "sess_old", createGate, sessions: [{ session_id: "other" }] });
  h.resolveHistory();
  await tick();
  const creating = h.elements["new-session-btn"].listeners.click();
  h.elements["session-list"].children[0].listeners.click();
  send(h, "旧会话不应收到");
  assert.equal(h.calls.filter((c) => c.url === "/api/chat").length, 0);
  assert.equal(h.calls.some((c) => c.url === "/api/sessions/other/history"), false);
  createGate.resolve("sess_new");
  await creating;
  send(h, "新会话消息");
  assert.equal(JSON.parse(h.calls.find((c) => c.url === "/api/chat").opts.body).session_id, "sess_new");
}

async function testLatestHistoryWins() {
  const a = deferred();
  const b = deferred();
  const h = harness({ sessions: [{ session_id: "a" }, { session_id: "b" }], histories: { a, b } });
  await tick();
  const [first, second] = h.elements["session-list"].children;
  first.listeners.click();
  second.listeners.click();
  assert.equal(h.elements.input.disabled, true);
  b.resolve([{ role: "user", text: "会话 B" }]);
  await tick();
  a.resolve([{ role: "user", text: "会话 A" }]);
  await tick();
  assert.equal(h.elements.messages.children[0].bubble.textContent, "会话 B");
  send(h, "发给 B");
  assert.equal(JSON.parse(h.calls.find((c) => c.url === "/api/chat").opts.body).session_id, "b");
}

async function testEveryApiRequestCarriesBearerIdentity() {
  const h = harness({ saved: "sess_saved" });
  await tick();
  h.resolveHistory();
  await tick();
  send(h, "测试身份头");
  await tick();
  const requests = h.calls.filter((c) => c.url !== "/api/config");
  assert.equal(requests.length > 0, true);
  for (const call of requests) {
    const headers = call.opts.headers;
    const auth = headers instanceof Headers
      ? headers.get("Authorization")
      : headers.Authorization;
    assert.equal(auth, "Bearer test-customer-token");
  }
}

async function testBrowserCredentialsAreUsedWithoutStoredToken() {
  const h = harness({ token: null });
  await tick();
  send(h, "测试");
  await tick();
  const chat = h.calls.find((call) => call.url === "/api/chat");
  assert.ok(chat);
  assert.equal(new Headers(chat.opts.headers).has("Authorization"), false);
  const sessions = h.calls.find((call) => call.url === "/api/sessions");
  assert.equal(sessions.opts.headers.has("Authorization"), false);
}

async function testHandoffRestoresAndReceivesFinalReply() {
  const snapshot = {session_id: "persisted", revision: 2, handoff: "人工处理中", messages: []};
  const nextSnapshot = {...snapshot, revision: 4, handoff: "已结束",
    messages: [{role: "staff", text: "已为您处理"}]};
  const h = harness({saved: "persisted", snapshot, nextSnapshot});
  await tick();
  await tick();
  const watch = h.calls.find(call => call.url === "/api/sessions/persisted/events?after=2");
  assert.equal(watch.opts.headers.Authorization, "Bearer test-customer-token");
  assert.equal(h.elements.messages.children[0].bubble.textContent, "已为您处理");
  assert.equal(h.elements["status-text"].textContent, "已结束");
  assert.equal(h.elements.input.disabled, true);
  assert.equal(h.elements["new-session-btn"].disabled, false);
  assert.equal(watch.opts.signal.aborted, true);
}

async function testTemporaryHistoryFailureKeepsSession() {
  const h = harness({ saved: "sess_saved", historyStatus: 503 });
  h.resolveHistory();
  await tick();
  assert.equal(h.storage.get("yk_cs_session"), "sess_saved");
  assert.equal(h.calls.some((c) => c.opts?.method === "POST"), false);
  assert.equal(h.elements.input.disabled, true);
}

async function testMissingHistoryCreatesReplacement() {
  const h = harness({ saved: "sess_missing", historyStatus: 404 });
  h.resolveHistory();
  await tick();
  assert.equal(h.storage.get("yk_cs_session"), "sess_server");
  assert.equal(h.elements.input.disabled, false);
}

const pending = { approval_id: "a1", order_id: "SO20260812003", status: "pending", amount: 199,
  created_at: "2026-12-10T10:00:00+08:00", expires_at: "2026-12-11T10:00:00+08:00" };

async function testApprovalRecoveredAndNotifiedOnce() {
  let rows = [pending];
  const h = harness({ saved: "lost", historyStatus: 404, approvals: () => rows });
  h.resolveHistory();
  await tick();
  const e = h.elements;
  assert.equal(e["refund-panel"].hidden, false);
  assert.match(e["refund-summary"].textContent, /待审批/);
  assert.match(e["refund-list"].innerHTML, /SO20260812003/);
  assert.match(e["refund-list"].innerHTML, /199.00/);
  assert.match(e["refund-list"].innerHTML, /截止/);
  rows = [{...pending, status: "approved", ticket_id: "TK101", decided_at: pending.expires_at}];
  await h.poll();
  assert.equal(h.timers.size, 0);
  assert.match(e["refund-notice"].textContent, /已通过/);
  assert.match(e["refund-list"].innerHTML, /TK101/);
  assert.doesNotMatch(e["refund-list"].innerHTML, /已到账/);
  e["refund-notice"].textContent = "";
  await e["refund-refresh"].listeners.click();
  assert.equal(e["refund-notice"].textContent, "");
  assert.equal(h.storage.size, 2);
}

async function testApprovalAfterChatAndTerminalStates() {
  let rows = [];
  const h = harness({approvals: () => rows});
  await tick();
  assert.equal(h.elements["refund-panel"].hidden, true);
  rows = [pending];
  send(h, "我想申请退款");
  await tick();
  assert.equal(h.elements["refund-panel"].hidden, false);
  rows = ["rejected", "expired", "invalidated"].map((status, i) =>
    ({...pending, status, approval_id: "a" + (i+1), order_id: "<img src=x>"}));
  await h.poll();
  const html = h.elements["refund-list"].innerHTML;
  for (const label of ["未通过", "已超时", "已失效"]) assert.ok(html.includes(label));
  assert.doesNotMatch(html, /<img/);
  assert.equal(h.timers.size, 0);
}

async function testApprovalFailureAndAuthLoss() {
  let response = [pending];
  const h = harness({approvals: () => response});
  await tick();
  response = 503;
  await h.poll();
  assert.match(h.elements["refund-summary"].textContent, /重试|失败/);
  assert.equal(h.elements.input.disabled, false);
  response = 401;
  await h.poll();
  assert.equal(h.elements["refund-list"].innerHTML, "");
  assert.equal(h.elements["refund-notice"].textContent, "");
  assert.equal(h.timers.size, 0);
}

async function testImmediateDecisionAfterEmptyListNotifiesOnce() {
  let rows = [];
  const h = harness({approvals: () => rows});
  await tick();
  rows = [{...pending, status: "approved", ticket_id: "TK202", decided_at: pending.expires_at}];
  send(h, "我要退款");
  await tick();
  const notice = h.elements["refund-notice"];
  assert.match(notice.textContent, /SO20260812003.*已通过/);
  notice.textContent = "";
  await h.elements["refund-refresh"].listeners.click();
  assert.equal(notice.textContent, "");
  assert.equal(h.timers.size, 0);
}

async function testApprovalProgressIndependentOfChatHistory() {
  let rows = [pending];
  const h = harness({saved: "unavailable", historyStatus: 503, approvals: () => rows});
  h.resolveHistory();
  await tick();
  assert.equal(h.elements.input.disabled, true);
  assert.equal(h.elements["refund-panel"].hidden, false);
  rows = [{...pending, status: "rejected"}];
  await h.poll();
  assert.match(h.elements["refund-notice"].textContent, /未通过/);
  rows = [{...pending, approval_id: "a2", order_id: "SO20260810001"}];
  await h.elements["refund-refresh"].listeners.click();
  assert.equal(h.elements["refund-notice"].textContent, "");
  h.page.hidden = true;
  await h.page.visibilitychange();
  assert.equal(h.timers.size, 0);
  h.page.hidden = false;
  await h.page.visibilitychange();
  assert.equal(h.timers.size, 1);
}

async function testLateApprovalResponseDoesNotReopenPolling() {
  const stale = deferred();
  let response = stale.promise;
  const h = harness({approvals: () => response});
  await tick();
  response = [{...pending, status: "expired"}];
  send(h, "查询退款审批进度");
  await tick();
  stale.resolve([pending]);
  await tick();
  assert.match(h.elements["refund-summary"].textContent, /已超时/);
  assert.equal(h.elements["refund-notice"].textContent, "");
  assert.equal(h.timers.size, 0);
}

(async () => {
  const tests = [testNoSavedSessionSkipsHistory, testSavedSessionLoadsHistoryOnce, testInputDisabledUntilSessionReady,
    testQuickPromptWaitsForSessionReady, testSendUsesServerSessionId, testNewSessionBlocksSendingUntilCreated,
    testLatestHistoryWins, testEveryApiRequestCarriesBearerIdentity, testBrowserCredentialsAreUsedWithoutStoredToken,
    testTemporaryHistoryFailureKeepsSession, testMissingHistoryCreatesReplacement, testHandoffRestoresAndReceivesFinalReply,
    testApprovalRecoveredAndNotifiedOnce, testApprovalAfterChatAndTerminalStates,
    testApprovalFailureAndAuthLoss, testLateApprovalResponseDoesNotReopenPolling,
    testImmediateDecisionAfterEmptyListNotifiesOnce, testApprovalProgressIndependentOfChatHistory,
    testRateLimitedChatPreservesDraftWithoutResending, testRateLimitedSessionShowsRetryDelay];
  let failed = 0;
  for (const test of tests) {
    try {
      await test();
      console.log(`PASS ${test.name}`);
    } catch (error) {
      failed += 1;
      console.error(`FAIL ${test.name}: ${error.message}`);
    }
  }
  if (failed) process.exitCode = 1;
})();

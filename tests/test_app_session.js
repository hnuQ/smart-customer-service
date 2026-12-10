"use strict";

// 原生前端会话初始化与 SSE 会话 ID 回归测试，不依赖浏览器或第三方包。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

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
  addEventListener(name, fn) { this.listeners[name] = fn; }
  appendChild(child) { this.children.push(child); return child; }
  querySelector(selector) {
    if (selector === ".bubble") return this.bubble || (this.bubble = new FakeElement());
    return new FakeElement();
  }
  remove() {}
}

function harness({ saved = null, historyStatus = 200, serverSessionId = "sess_server", quickPrompts = [] } = {}) {
  const ids = ["messages", "input", "send-btn", "new-session-btn", "quick-prompts",
    "session-list", "agent-name", "agent-avatar", "model-badge", "status-dot", "status-text"];
  const elements = Object.fromEntries(ids.map((id) => [id, new FakeElement()]));
  const calls = [];
  let resolveHistory;
  const historyGate = new Promise((resolve) => { resolveHistory = resolve; });
  const storage = new Map(saved ? [["yk_cs_session", saved]] : []);
  const context = {
    document: { getElementById: (id) => elements[id], createElement: () => new FakeElement() },
    localStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
    },
    TextDecoder,
    fetch: async (url, opts) => {
      calls.push({ url, opts });
      if (url === "/api/config") {
        return { ok: true, json: async () => ({ agent_name: "小云", model_provider: "mock", model_name: "离线", quick_prompts: quickPrompts }) };
      }
      if (url === "/api/sessions" && opts.method === "POST") {
        return { ok: true, json: async () => ({ session_id: serverSessionId }) };
      }
      if (url === "/api/sessions" && opts.method !== "POST") {
        return { ok: true, json: async () => ({ sessions: [] }) };
      }
      if (url.endsWith("/history")) {
        await historyGate;
        return { ok: historyStatus === 200, status: historyStatus, json: async () => ({ messages: [] }) };
      }
      throw new Error(`未模拟的请求：${url}`);
    },
  };
  vm.runInNewContext(source, context, { filename: "app.js" });
  return { calls, elements, storage, resolveHistory };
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
  const h = harness();
  await tick();
  await tick();
  h.elements.input.value = "测试";
  h.elements["send-btn"].listeners.click();
  await tick();
  const chat = h.calls.filter((c) => c.url === "/api/chat");
  assert.equal(chat.length, 1);
  assert.equal(JSON.parse(chat[0].opts.body).session_id, "sess_server");
}

(async () => {
  const tests = [testNoSavedSessionSkipsHistory, testSavedSessionLoadsHistoryOnce, testInputDisabledUntilSessionReady,
    testQuickPromptWaitsForSessionReady, testSendUsesServerSessionId];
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

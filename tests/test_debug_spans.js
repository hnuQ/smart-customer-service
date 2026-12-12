"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

test("Fire Trace renders nested standard spans with storage timing", () => {
  const callTree = {};
  const storage = { getItem: () => null };
  const ui = {
    document: { addEventListener() {}, querySelector: () => callTree },
    localStorage: storage, sessionStorage: storage,
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../web/debug.js"), "utf8"), ui);
  const spans = ["root", "agent", "tool", "storage"].map((kind, i) => ({
    kind, id: (i + 1).toString(16).padStart(16, "0"),
    parent: i ? i.toString(16).padStart(16, "0") : null,
    name: ["POST /api/chat", "agent.reply_stream", "tool.search_faq", "json.read"][i],
    duration_ms: 8 - i, status: "ok",
  }));
  const trace = { total_ms: 8, spans: spans.slice().reverse() };
  let node = ui.buildSpanTreeFromTrace(trace);
  for (const span of spans) {
    assert.equal(node.children.length, 1);
    node = node.children[0];
    assert.equal(node.id, span.id);
  }
  ui.renderCallTree(trace);
  assert.match(callTree.innerHTML, /data-kind="storage"/);
  assert.match(callTree.innerHTML, /json.read/);
  assert.match(callTree.innerHTML, /存储/);
});

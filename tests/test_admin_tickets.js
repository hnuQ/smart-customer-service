"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/admin.js"), "utf8");

function ticketPage(ticketList) {
  const elements = new Map();
  const select = (id) => {
    if (!elements.has(id)) {
      elements.set(id, {
        value: "", classList: { add() {}, remove() {} },
        addEventListener(event, handler) { this[event] = handler; },
      });
    }
    return elements.get(id);
  };
  const button = select("row-button");
  button.getAttribute = () => ticketList.tickets[0].ticket_id;
  const requests = [];
  const context = {
    document: {
      querySelector: (id) => id === "#ticketGroup" &&
        !select("#ticketModalBody").innerHTML.includes('id="ticketGroup"') ? null : select(id),
      querySelectorAll: (id) => id === "#ticketBody .btn" ? [button] : [],
    },
    localStorage: { getItem: () => "test-staff-token" },
    window: {}, Headers, setTimeout() {}, clearTimeout() {}, setInterval() {},
    fetch: async (url, options) => {
      if (options.method === "PATCH") requests.push(JSON.parse(options.body));
      return { ok: true, json: async () => url === "/api/admin/tickets" ? ticketList : {} };
    },
  };
  vm.runInNewContext(source, context);
  return { select, button, requests };
}

test("admin can submit a server-provided group for an ungrouped ticket", async () => {
  const page = ticketPage({
    tickets: [{ ticket_id: "TK_TEST", status: "待处理" }],
    assignable_groups: ["after_sales_b"],
  });
  await page.select("#refreshTickets").click();
  page.button.click();
  assert.match(page.select("#ticketModalBody").innerHTML, /<option value="after_sales_b">/);
  page.select("#ticketGroup").value = "after_sales_b";
  await page.select("#ticketModalSave").click();
  assert.equal(page.requests[0].group, "after_sales_b");
});

test("ordinary ticket updates omit the assignment field", async () => {
  const page = ticketPage({ tickets: [{ ticket_id: "TK_TEST", group: "after_sales_b", status: "处理中" }] });
  await page.select("#refreshTickets").click();
  page.button.click();
  assert.doesNotMatch(page.select("#ticketModalBody").innerHTML, /id="ticketGroup"/);
  await page.select("#ticketModalSave").click();
  assert.equal("group" in page.requests[0], false);
});

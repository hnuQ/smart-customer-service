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
  const decisions = [];
  const decisionButtons = ["approve", "reject"].map((action) => ({
    ...select(action), dataset: { action, id: "approval-1" },
  }));
  const context = {
    document: {
      querySelector: (id) => id === "#ticketGroup" &&
        !select("#ticketModalBody").innerHTML.includes('id="ticketGroup"') ? null : select(id),
      querySelectorAll: (id) => {
        if (id === "#ticketBody .btn" && ticketList.tickets.length) return [button];
        if (id === "#refundApprovalBody button" &&
          select("#refundApprovalBody").innerHTML.includes('data-action="approve"')) return decisionButtons;
        return [];
      },
    },
    localStorage: { getItem: () => "test-staff-token" },
    window: {}, Headers, setTimeout() {}, clearTimeout() {}, setInterval() {},
    fetch: async (url, options) => {
      if (url === "/api/admin/faq") return { ok: true, json: async () => ticketList.faq || {} };
      if (options.method === "PATCH") requests.push(JSON.parse(options.body));
      if (url.startsWith("/api/admin/refund-approvals/")) {
        const { action } = JSON.parse(options.body);
        decisions.push({ url, action });
        const [approval] = ticketList.refund_approvals;
        approval.status = action === "approve" ? "approved" : "rejected";
        if (approval.status === "approved") approval.ticket_id = "TK_APPROVED";
        return { ok: true, json: async () => ({ approval }) };
      }
      return { ok: true, json: async () => url === "/api/admin/tickets" ? ticketList : {} };
    },
  };
  vm.runInNewContext(source, context);
  return { select, button, requests, decisions, decisionButtons, refreshFaq: context.refreshFaq };
}

test("custom knowledge is clearly read-only and source labels are escaped", async () => {
  const faq = {read_only: true, entries: [{title: "提货", content: "周一", source: "<门店>", id: "pickup"}]};
  const page = ticketPage({ tickets: [], faq });
  await page.refreshFaq();
  assert.equal(page.select("#newFaq").disabled, true);
  assert.match(page.select("#faqMode").textContent, /只读/);
  assert.match(page.select("#faqBody").innerHTML, /&lt;门店&gt;/);
  assert.doesNotMatch(page.select("#faqBody").innerHTML, /data-act=/);
  faq.read_only = false;
  await page.refreshFaq();
  assert.equal(page.select("#newFaq").disabled, false);
  assert.match(page.select("#faqBody").innerHTML, /data-act="edit"/);
});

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
  assert.equal(page.select("#refundApprovals").hidden, true);
});

for (const [action, label] of [["approve", "已批准"], ["reject", "已拒绝"]]) {
  test(`admin can ${action} a refund and see its final state`, async () => {
    const page = ticketPage({
      tickets: [],
      refund_approvals: [{
        approval_id: "approval-1", order_id: "SO_TEST", status: "pending", amount: 500,
        detail: "申请退回<礼物>", expires_at: "2026-12-12T12:00:00+00:00",
      }],
    });
    await page.select("#refreshTickets").click();
    assert.equal(page.select("#refundApprovals").hidden, false);
    const table = page.select("#refundApprovalBody");
    assert.match(table.innerHTML, /待审批/);
    assert.match(table.innerHTML, /&lt;礼物&gt;/);
    await page.decisionButtons.find((button) => button.dataset.action === action).click();
    assert.deepEqual(page.decisions, [{ url: "/api/admin/refund-approvals/approval-1", action }]);
    assert.ok(table.innerHTML.includes(label));
    assert.doesNotMatch(table.innerHTML, /data-action=/);
    if (action === "approve") assert.match(table.innerHTML, /TK_APPROVED/);
  });
}

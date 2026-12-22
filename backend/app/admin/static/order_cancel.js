// Admin "Cancel order" action on the Order Details panel (feature 2) - kept OUT of chats.js so it
// stays isolated like order_edit.js / exchange_start.js. Exposes a single global `OrderCancel` that
// chats.js's renderOrderDetail calls, rendering into #order-cancel.
//
// The button opens a dialog that collects a reason category (mapped to Shopify OrderCancelReason), a
// REQUIRED short free-text reason the bot may relay to the customer, a restock checkbox (default on),
// and - only for a paid (prepaid) order - a refund checkbox. The POST to /admin/orders/{name}/cancel
// re-fetches + ownership-checks the order server-side, refuses an already-cancelled order, cancels
// via Shopify (no customer notification), and stores the customer-facing reason so the bot can
// answer "why was my order cancelled?". On success the panel reloads.
"use strict";

(function () {
  const REASONS = [
    ["CUSTOMER", "Customer request"],
    ["INVENTORY", "Out of stock"],
    ["DECLINED", "Payment declined"],
    ["FRAUD", "Suspected fraud"],
    ["STAFF", "Staff / store decision"],
    ["OTHER", "Other"],
  ];
  const PAID_STATES = ["PAID", "PARTIALLY_PAID", "AUTHORIZED"];
  const MAX_REASON = 300;

  function cEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function cRequest(path, body) {
    const res = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (res.status === 401) {
      window.location.href = "/admin/ui/";
      throw new Error("not authenticated");
    }
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-JSON */ }
    return { ok: res.ok, status: res.status, data: data };
  }

  function errorText(resp) {
    const d = resp.data || {};
    const msg = d.error || (d.detail && (d.detail.error || d.detail)) ||
      ("Request failed (" + resp.status + ").");
    return typeof msg === "string" ? msg : JSON.stringify(msg);
  }

  function isPaid(order) {
    return PAID_STATES.indexOf((order.financial_status || "").toUpperCase()) !== -1;
  }

  function path(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/cancel";
  }

  function renderButton(container, ctx, order) {
    container.innerHTML = "";
    if (order.cancelled_at) {
      container.appendChild(cEl("div", "oe-muted", "This order is cancelled."));
      return;
    }
    const head = cEl("div", "oe-section-head");
    head.appendChild(cEl("h4", null, "Cancel order"));
    const btn = cEl("button", "oe-edit-btn", "Cancel order");
    btn.type = "button";
    head.appendChild(btn);
    container.appendChild(head);
    btn.addEventListener("click", () => renderDialog(container, ctx, order));
  }

  function renderDialog(container, ctx, order) {
    container.innerHTML = "";
    container.appendChild(cEl("h4", null, "Cancel this order"));

    // Reason category
    const catWrap = cEl("div", "oe-field");
    catWrap.appendChild(cEl("label", "oe-label", "Reason (internal)"));
    const catSelect = cEl("select", "exchange-status-select");
    catSelect.setAttribute("aria-label", "Cancellation reason category");
    for (const [value, label] of REASONS) {
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = label;
      catSelect.appendChild(opt);
    }
    catWrap.appendChild(catSelect);
    container.appendChild(catWrap);

    // Required customer-facing reason
    const reasonWrap = cEl("div", "oe-field");
    reasonWrap.appendChild(cEl("label", "oe-label", "Reason to tell the customer (required)"));
    const reason = document.createElement("textarea");
    reason.className = "oe-input";
    reason.rows = 2;
    reason.maxLength = MAX_REASON;
    reason.setAttribute("aria-label", "Reason to tell the customer");
    reasonWrap.appendChild(reason);
    container.appendChild(reasonWrap);

    // Restock (default on)
    const restockWrap = cEl("label", "ex-override");
    restockWrap.style.color = "#3b4a54";
    const restock = document.createElement("input");
    restock.type = "checkbox";
    restock.checked = true;
    restockWrap.appendChild(restock);
    restockWrap.appendChild(document.createTextNode(" Restock the items"));
    container.appendChild(restockWrap);

    // Refund - only for a paid (prepaid) order; COD has nothing to refund
    let refund = null;
    if (isPaid(order)) {
      const refundWrap = cEl("label", "ex-override");
      refundWrap.style.color = "#3b4a54";
      refund = document.createElement("input");
      refund.type = "checkbox";
      refundWrap.appendChild(refund);
      refundWrap.appendChild(document.createTextNode(" Refund the payment"));
      container.appendChild(refundWrap);
    }

    const status = cEl("div", "oe-status");
    const confirmBtn = cEl("button", "oe-save-btn", "Cancel order");
    confirmBtn.type = "button";
    const backBtn = cEl("button", "oe-cancel-btn", "Keep order");
    backBtn.type = "button";
    const actions = cEl("div", "oe-actions");
    actions.appendChild(confirmBtn);
    actions.appendChild(backBtn);
    container.appendChild(actions);
    container.appendChild(status);

    backBtn.addEventListener("click", () => renderButton(container, ctx, order));

    confirmBtn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";
      const reasonVal = reason.value.trim();
      if (!reasonVal) {
        status.textContent = "Enter the reason to tell the customer.";
        status.className = "oe-status oe-error";
        return;
      }
      if (!window.confirm("Cancel this order? This cannot be undone. No message is sent to the customer.")) return;
      confirmBtn.disabled = true;
      try {
        const payload = {
          thread_id: ctx.threadId,
          reason_category: catSelect.value,
          customer_reason: reasonVal,
          restock: restock.checked,
        };
        if (refund) payload.refund = refund.checked;
        const resp = await cRequest(path(ctx), payload);
        if (resp.ok) {
          const note = resp.data && resp.data.reason_stored === false
            ? "Order cancelled. (The customer-facing reason could not be saved.)"
            : "Order cancelled.";
          status.textContent = note;
          status.className = "oe-status oe-ok";
          ctx.reload();
          return;
        }
        status.textContent = errorText(resp);
        status.className = "oe-status oe-error";
      } catch (e) {
        status.textContent = e.message;
        status.className = "oe-status oe-error";
      } finally {
        confirmBtn.disabled = false;
      }
    });
  }

  function render(order, ctx) {
    const container = document.getElementById("order-cancel");
    if (!container) return;
    container.style.display = "block";
    renderButton(container, { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload }, order);
  }

  window.OrderCancel = { render: render };
})();

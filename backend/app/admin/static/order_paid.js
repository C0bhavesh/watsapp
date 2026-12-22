// Admin "Mark as paid" action on the Order Details panel (feature 3) - kept OUT of chats.js so it
// stays isolated like order_edit.js / exchange_start.js. Exposes a single global `OrderPaid` that
// chats.js's renderOrderDetail calls, rendering into #order-paid.
//
// The button shows ONLY for a COD / payment-pending order that is not cancelled. A confirm step
// warns it is irreversible, then POSTs to /admin/orders/{name}/mark-paid, which re-fetches +
// ownership-checks the order server-side and runs Shopify orderMarkAsPaid. On success the panel
// reloads so the Payment status row shows Paid.
"use strict";

(function () {
  const MARKABLE = ["PENDING", "AUTHORIZED", "PARTIALLY_PAID"];

  function pEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function pRequest(path, body) {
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

  function isMarkable(order) {
    if (order.cancelled_at) return false;
    return MARKABLE.indexOf((order.financial_status || "").toUpperCase()) !== -1;
  }

  function path(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/mark-paid";
  }

  function render(order, ctx) {
    const container = document.getElementById("order-paid");
    if (!container) return;
    container.innerHTML = "";
    // Only offer the action for an unpaid, not-cancelled order (the server re-gates it too).
    if (!isMarkable(order)) {
      container.style.display = "none";
      return;
    }
    container.style.display = "block";
    const head = pEl("div", "oe-section-head");
    head.appendChild(pEl("h4", null, "Payment"));
    const btn = pEl("button", "oe-edit-btn", "Mark as paid");
    btn.type = "button";
    head.appendChild(btn);
    container.appendChild(head);
    const status = pEl("div", "oe-status");
    container.appendChild(status);

    btn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";
      if (!window.confirm("Mark this order as paid? This cannot be undone.")) return;
      btn.disabled = true;
      try {
        const resp = await pRequest(path(ctx), { thread_id: ctx.threadId });
        if (resp.ok) {
          status.textContent = "Marked as paid.";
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
        btn.disabled = false;
      }
    });
  }

  window.OrderPaid = {
    render: function (order, ctx) {
      render(order, { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload });
    },
  };
})();

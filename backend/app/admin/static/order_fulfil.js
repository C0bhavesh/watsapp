// Admin "Dispatch" / "Update tracking" action on the Order Details panel (feature 1) - kept OUT of
// chats.js so it stays isolated like order_edit.js / exchange_start.js. Exposes a single global
// `OrderFulfil` that chats.js's renderOrderDetail calls, rendering into #order-fulfil.
//
// Not dispatched -> a "Dispatch" form (courier, tracking number, tracking URL) that POSTs to
// /admin/orders/{name}/dispatch and creates the Shopify fulfillment. Already dispatched -> the same
// form, prefilled, updates the existing fulfillment's tracking. The server re-fetches + ownership-
// checks the order, refuses a cancelled / nothing-to-dispatch order, and never notifies the
// customer. On success the panel reloads so the Courier / Tracking # rows show Shopify's truth.
"use strict";

(function () {
  function fEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function fRequest(path, body) {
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

  function isDispatched(order) {
    const s = (order.fulfillment_status || "").toUpperCase();
    if (s && s !== "UNFULFILLED") return true;
    return (order.fulfillments || []).length > 0;
  }

  function path(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/dispatch";
  }

  function renderButton(container, ctx, order) {
    container.innerHTML = "";
    if (order.cancelled_at) return;  // cancelled orders cannot be dispatched
    const dispatched = isDispatched(order);
    const head = fEl("div", "oe-section-head");
    head.appendChild(fEl("h4", null, "Courier & tracking"));
    const btn = fEl("button", "oe-edit-btn", dispatched ? "Update tracking" : "Dispatch");
    btn.type = "button";
    head.appendChild(btn);
    container.appendChild(head);
    btn.addEventListener("click", () => renderForm(container, ctx, order, dispatched));
  }

  function renderForm(container, ctx, order, dispatched) {
    container.innerHTML = "";
    container.appendChild(fEl("h4", null, dispatched ? "Update tracking" : "Dispatch order"));

    const courier = inputField(container, "Courier", dispatched ? (order.tracking_company || "") : "");
    const number = inputField(container, "Tracking number",
      dispatched ? (order.tracking_number || "") : "");
    const url = inputField(container, "Tracking URL (optional)",
      dispatched ? (order.tracking_url || "") : "");

    const status = fEl("div", "oe-status");
    const confirmBtn = fEl("button", "oe-save-btn", dispatched ? "Update tracking" : "Dispatch");
    confirmBtn.type = "button";
    const cancelBtn = fEl("button", "oe-cancel-btn", "Cancel");
    cancelBtn.type = "button";
    const actions = fEl("div", "oe-actions");
    actions.appendChild(confirmBtn);
    actions.appendChild(cancelBtn);
    container.appendChild(actions);
    container.appendChild(status);

    cancelBtn.addEventListener("click", () => renderButton(container, ctx, order));

    confirmBtn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";
      const courierVal = courier.value.trim();
      const numberVal = number.value.trim();
      if (!courierVal || !numberVal) {
        status.textContent = "Courier and tracking number are required.";
        status.className = "oe-status oe-error";
        return;
      }
      const verb = dispatched ? "Update the tracking for" : "Dispatch";
      if (!window.confirm(verb + " this order? No message is sent to the customer.")) return;
      confirmBtn.disabled = true;
      try {
        const resp = await fRequest(path(ctx), {
          thread_id: ctx.threadId,
          courier: courierVal,
          tracking_number: numberVal,
          tracking_url: url.value.trim() || null,
        });
        if (resp.ok) {
          status.textContent = "Saved to Shopify.";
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

  function inputField(container, label, value) {
    const wrap = fEl("div", "oe-field");
    const lbl = fEl("label", "oe-label", label);
    const input = document.createElement("input");
    input.type = "text";
    input.className = "oe-input";
    input.value = value || "";
    input.setAttribute("aria-label", label);
    wrap.appendChild(lbl);
    wrap.appendChild(input);
    container.appendChild(wrap);
    return input;
  }

  // `order` is the mirror order dict from GET /admin/conversations/{id}; `ctx` supplies
  // { threadId, reload }. Renders the collapsed Dispatch / Update-tracking control into #order-fulfil.
  function render(order, ctx) {
    const container = document.getElementById("order-fulfil");
    if (!container) return;
    container.style.display = "block";
    renderButton(container, { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload }, order);
  }

  window.OrderFulfil = { render: render };
})();

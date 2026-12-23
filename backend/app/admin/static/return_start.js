// Manual "Start return" action on the Order Details panel (sub-project C) - kept OUT of chats.js so
// the record-a-return code stays separate. Exposes a single global `ReturnStart` that chats.js's
// renderOrderDetail calls, rendering into #order-return.
//
// It records a Shopify return ONLY - no refund, no restock, no customer message - as an audited
// admin override of the no-returns-after-delivery policy. The button is shown only for a delivered,
// non-cancelled order. The dialog data (eligibility in plain words, the returnable lines with their
// remaining returnable quantity, and the reason list) comes from GET /admin/orders/{name}/return;
// the create goes to POST /admin/orders/{name}/return, which re-fetches + ownership-checks
// server-side, re-enforces eligibility, refuses an order that already has an exchange or an open
// return, and validates every ticked line against the live returnable set. On success the panel
// reloads. All rendering uses textContent (never innerHTML with data).
"use strict";

(function () {
  function rsEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function rsRequest(path, method, body) {
    const opts = { method, credentials: "same-origin" };
    if (method !== "GET") {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body || {});
    }
    const res = await fetch(path, opts);
    if (res.status === 401) {
      window.location.href = "/admin/ui/";
      throw new Error("not authenticated");
    }
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-JSON */ }
    return { ok: res.ok, status: res.status, data: data };
  }

  function returnPath(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/return";
  }

  function errorText(resp) {
    const d = resp.data || {};
    const msg = d.error || (d.detail && (d.detail.error || d.detail)) ||
      ("Request failed (" + resp.status + ").");
    return typeof msg === "string" ? msg : JSON.stringify(msg);
  }

  // Delivered, non-cancelled order only: use the mirror's own normalized delivered token. This is
  // just a client-side gate for SHOWING the button -- the server re-checks eligibility with the
  // authoritative RTO-aware rule (fulfillment_is_genuinely_delivered) on every GET and POST, so a
  // stale/optimistic mirror can never actually record a return on a not-genuinely-delivered order.
  function isReturnable(order) {
    if (!order || order.cancelled_at) return false;
    const fs = order.fulfillments || [];
    return fs.some((f) => f && f.shipment_status === "delivered");
  }

  // ----------------------------------------------------------------- collapsed state

  function renderButton(container, ctx) {
    container.innerHTML = "";
    const head = rsEl("div", "oe-section-head");
    head.appendChild(rsEl("h4", null, "Return (manual)"));
    const startBtn = rsEl("button", "oe-edit-btn", "Start return");
    startBtn.type = "button";
    head.appendChild(startBtn);
    container.appendChild(head);
    startBtn.addEventListener("click", () => openDialog(container, ctx));
  }

  async function openDialog(container, ctx) {
    container.innerHTML = "";
    container.appendChild(rsEl("div", "oe-loading", "Loading return options from Shopify..."));
    let resp;
    try {
      resp = await rsRequest(returnPath(ctx) + "?thread_id=" + encodeURIComponent(ctx.threadId), "GET");
    } catch (e) {
      container.innerHTML = "";
      container.appendChild(rsEl("div", "oe-error", e.message));
      return;
    }
    if (!resp.ok) {
      container.innerHTML = "";
      container.appendChild(rsEl("div", "oe-error", "Could not load return options from Shopify."));
      appendClose(container, ctx);
      return;
    }
    renderDialog(container, ctx, resp.data);
  }

  function appendClose(container, ctx) {
    const back = rsEl("button", "oe-cancel-btn", "Close");
    back.type = "button";
    back.addEventListener("click", () => renderButton(container, ctx));
    container.appendChild(back);
  }

  // ----------------------------------------------------------------- dialog

  function renderDialog(container, ctx, data) {
    container.innerHTML = "";
    container.appendChild(rsEl("h4", null, "Start a return"));

    const reason = String(data.eligibility_reason || "");
    const shown = reason ? reason.charAt(0).toUpperCase() + reason.slice(1) : "";
    container.appendChild(rsEl("div", "ex-eligibility " + (data.eligible ? "ex-ok" : "ex-warn"), shown));

    if (data.already_exchanged) {
      container.appendChild(rsEl("div", "oe-error",
        "An exchange request already exists for this order (status: " +
        data.already_exchanged.status + "). A return and an exchange cannot both be recorded."));
      appendClose(container, ctx);
      return;
    }
    if (data.open_return) {
      container.appendChild(rsEl("div", "oe-error",
        "This order already has an open return (status: " + (data.open_return.status || "open") + ")."));
      appendClose(container, ctx);
      return;
    }
    if (!data.eligible) {
      container.appendChild(rsEl("div", "oe-error",
        "This order is not eligible for a return."));
      appendClose(container, ctx);
      return;
    }

    const items = data.items || [];
    if (!items.length) {
      container.appendChild(rsEl("div", "oe-error", "This order has no returnable items."));
      appendClose(container, ctx);
      return;
    }

    container.appendChild(rsEl("div", "rs-note",
      "Records the return in Shopify only - no refund, no restock, and no message to the customer."));

    const reasons = data.reasons || [];
    const rows = items.map((it) => buildItemRow(it, reasons));
    for (const row of rows) container.appendChild(row.el);

    const status = rsEl("div", "oe-status");
    const confirmBtn = rsEl("button", "oe-save-btn", "Record return");
    confirmBtn.type = "button";
    const cancelBtn = rsEl("button", "oe-cancel-btn", "Cancel");
    cancelBtn.type = "button";
    const actions = rsEl("div", "oe-actions");
    actions.appendChild(confirmBtn);
    actions.appendChild(cancelBtn);
    container.appendChild(actions);
    container.appendChild(status);

    cancelBtn.addEventListener("click", () => renderButton(container, ctx));

    confirmBtn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";
      const payloadItems = [];
      for (const row of rows) {
        if (!row.checkbox.checked) continue;
        const reasonVal = row.reasonSelect.value;
        if (!reasonVal) { fail(status, "Choose a reason for each ticked item."); return; }
        const noteVal = row.noteInput.value.trim();
        if (reasonVal === "OTHER" && !noteVal) {
          fail(status, "A note is required when the reason is Other.");
          return;
        }
        const qty = Number(row.qtyInput.value);
        if (!Number.isInteger(qty) || qty < 1 || qty > row.max) {
          fail(status, "Quantity for each item must be between 1 and its returnable amount.");
          return;
        }
        const entry = {
          fulfillment_line_item_id: row.gid,
          quantity: qty,
          reason: reasonVal,
        };
        if (noteVal) entry.note = noteVal;
        payloadItems.push(entry);
      }
      if (!payloadItems.length) { fail(status, "Tick at least one item to return."); return; }
      if (!window.confirm("Record a return for " + payloadItems.length +
        " item(s)? No refund is issued and no message is sent to the customer.")) return;

      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      try {
        const resp = await rsRequest(returnPath(ctx), "POST", {
          thread_id: ctx.threadId, items: payloadItems,
        });
        if (resp.ok) {
          // Committed: keep BOTH buttons disabled (no second submit) and await the reload so the
          // panel re-renders Shopify's truth. Never re-enable on success.
          status.textContent = "Return recorded.";
          status.className = "oe-status oe-ok";
          await ctx.reload();
          return;
        }
        // Failure: re-enable so the admin can correct and retry.
        fail(status, errorText(resp));
        confirmBtn.disabled = false;
        cancelBtn.disabled = false;
      } catch (e) {
        fail(status, e.message);
        confirmBtn.disabled = false;
        cancelBtn.disabled = false;
      }
    });
  }

  function fail(status, text) {
    status.textContent = text;
    status.className = "oe-status oe-error";
  }

  function buildItemRow(it, reasons) {
    const max = Number(it.returnable_quantity) || 1;
    const el = rsEl("div", "rs-item");

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";

    const label = rsEl("label", "rs-item-label");
    label.appendChild(checkbox);
    let title = it.title || "Item";
    if (it.variant_title) title += " (" + it.variant_title + ")";
    label.appendChild(document.createTextNode(" " + title + "  -  up to " + max));
    el.appendChild(label);

    const qtyInput = document.createElement("input");
    qtyInput.type = "number";
    qtyInput.min = "1";
    qtyInput.max = String(max);
    qtyInput.value = "1";
    qtyInput.className = "rs-qty";
    qtyInput.setAttribute("aria-label", "Quantity to return");
    el.appendChild(qtyInput);

    const reasonSelect = rsEl("select", "rs-reason");
    reasonSelect.setAttribute("aria-label", "Return reason");
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Reason...";
    placeholder.selected = true;
    reasonSelect.appendChild(placeholder);
    for (const r of reasons) {
      const opt = document.createElement("option");
      opt.value = r.value;
      opt.textContent = r.label;
      reasonSelect.appendChild(opt);
    }
    el.appendChild(reasonSelect);

    const noteInput = document.createElement("input");
    noteInput.type = "text";
    noteInput.maxLength = 255;
    noteInput.className = "rs-note-input";
    noteInput.placeholder = "Note (required for Other)";
    noteInput.setAttribute("aria-label", "Return note");
    el.appendChild(noteInput);

    return { el, checkbox, qtyInput, reasonSelect, noteInput, gid: it.fulfillment_line_item_id, max };
  }

  // ----------------------------------------------------------------- public API

  // `order` is the mirror order dict from GET /admin/conversations/{id}; `ctx` supplies
  // { threadId, enabled, reload }. Renders the collapsed "Start return" button into #order-return -
  // but only when the server-side return_button switch is ON (ctx.enabled, security M2, default OFF)
  // AND for a delivered, non-cancelled order (the server re-checks eligibility + the switch too).
  function render(order, ctx) {
    const container = document.getElementById("order-return");
    if (!container) return;
    if (!ctx.enabled || !isReturnable(order)) {
      container.innerHTML = "";
      container.style.display = "none";
      return;
    }
    container.style.display = "block";
    renderButton(container, { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload });
  }

  window.ReturnStart = { render: render };
})();

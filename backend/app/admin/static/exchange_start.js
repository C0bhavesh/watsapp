// Manual "Start exchange" action on the Order Details panel (sub-project B) - kept OUT of chats.js
// so the create-exchange code stays separate from the thread-list and the existing exchange-status
// editor (renderExchangeDetail). Exposes a single global `ExchangeStart` that chats.js's
// renderOrderDetail calls, rendering into #order-exchange-start.
//
// The button opens a dialog whose data (eligibility in plain words, the item picker, and the size
// dropdown with live stock) comes from GET /admin/orders/{name}/exchange. The create goes to
// POST /admin/orders/{name}/exchange, which re-fetches + ownership-checks server-side, re-enforces
// the eligibility window (an ineligible order needs the explicit Start-anyway override), validates
// the chosen size against the live variant list and re-checks stock. v1 sends NO customer message;
// on success the panel reloads so the new request shows in the Exchange section above.
"use strict";

(function () {
  function exEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function exRequest(path, method, body) {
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

  function dialogPath(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/exchange";
  }

  function errorText(resp) {
    const d = resp.data || {};
    const msg = d.error || (d.detail && (d.detail.error || d.detail)) ||
      ("Request failed (" + resp.status + ").");
    return typeof msg === "string" ? msg : JSON.stringify(msg);
  }

  // ----------------------------------------------------------------- collapsed state

  function renderButton(container, ctx) {
    container.innerHTML = "";
    const head = exEl("div", "oe-section-head");
    head.appendChild(exEl("h4", null, "Exchange (manual)"));
    const startBtn = exEl("button", "oe-edit-btn", "Start exchange");
    startBtn.type = "button";
    head.appendChild(startBtn);
    container.appendChild(head);
    startBtn.addEventListener("click", () => openDialog(container, ctx));
  }

  async function openDialog(container, ctx) {
    container.innerHTML = "";
    container.appendChild(exEl("div", "oe-loading", "Loading exchange options from Shopify..."));
    let resp;
    try {
      resp = await exRequest(dialogPath(ctx) + "?thread_id=" + encodeURIComponent(ctx.threadId), "GET");
    } catch (e) {
      container.innerHTML = "";
      container.appendChild(exEl("div", "oe-error", e.message));
      return;
    }
    if (!resp.ok) {
      container.innerHTML = "";
      const err = exEl("div", "oe-error", "Could not load exchange options from Shopify.");
      container.appendChild(err);
      const back = exEl("button", "oe-cancel-btn", "Close");
      back.type = "button";
      back.addEventListener("click", () => renderButton(container, ctx));
      container.appendChild(back);
      return;
    }
    renderDialog(container, ctx, resp.data);
  }

  // ----------------------------------------------------------------- dialog

  function renderDialog(container, ctx, data) {
    container.innerHTML = "";
    container.appendChild(exEl("h4", null, "Start an exchange"));

    // Eligibility, in the server's own plain words. Capitalise the first letter for display only.
    const reason = String(data.eligibility_reason || "");
    const shown = reason ? reason.charAt(0).toUpperCase() + reason.slice(1) : "";
    const elig = exEl("div", "ex-eligibility " + (data.eligible ? "ex-ok" : "ex-warn"), shown);
    container.appendChild(elig);

    // A cancelled order is a HARD block (owner decision): never overridable, so offer no create -
    // just the reason and a Close button. The server refuses it too (409, no needs_override).
    if (data.eligibility_code === "cancelled") {
      container.appendChild(exEl("div", "oe-error",
        "This order is cancelled; an exchange cannot be started for it."));
      const back = exEl("button", "oe-cancel-btn", "Close");
      back.type = "button";
      back.addEventListener("click", () => renderButton(container, ctx));
      container.appendChild(back);
      return;
    }

    if (data.already_exchanged) {
      const note = exEl("div", "oe-error",
        "An exchange request already exists for this order (status: " +
        data.already_exchanged.status + "). Manage it in the Exchange section above.");
      container.appendChild(note);
      const back = exEl("button", "oe-cancel-btn", "Close");
      back.type = "button";
      back.addEventListener("click", () => renderButton(container, ctx));
      container.appendChild(back);
      return;
    }

    const items = data.items || [];
    if (!items.length) {
      container.appendChild(exEl("div", "oe-error", "This order has no items to exchange."));
      const back = exEl("button", "oe-cancel-btn", "Close");
      back.type = "button";
      back.addEventListener("click", () => renderButton(container, ctx));
      container.appendChild(back);
      return;
    }

    // Item picker (only when there is more than one line).
    let selectedIndex = items[0].index;
    const sizeWrap = exEl("div", "ex-field");
    const sizeLabel = exEl("label", "oe-label", "Size to exchange to");
    sizeLabel.setAttribute("for", "ex-size");
    const sizeSelect = exEl("select", "exchange-status-select");
    sizeSelect.id = "ex-size";
    sizeSelect.setAttribute("aria-label", "Size to exchange to");

    function fillSizes() {
      sizeSelect.innerHTML = "";
      const item = items.find((it) => it.index === selectedIndex) || items[0];
      const sizes = item.sizes || [];
      if (!sizes.length) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "No sizes available";
        opt.disabled = true;
        opt.selected = true;
        sizeSelect.appendChild(opt);
        return;
      }
      for (const s of sizes) {
        const opt = document.createElement("option");
        opt.value = s.size;
        // Out-of-stock sizes are SHOWN but not selectable (the server refuses them too).
        opt.textContent = s.available ? s.size : s.size + " (out of stock)";
        opt.disabled = !s.available;
        sizeSelect.appendChild(opt);
      }
      // Pick the first in-stock size by default.
      const firstAvail = sizes.find((s) => s.available);
      if (firstAvail) sizeSelect.value = firstAvail.size;
    }

    if (items.length > 1) {
      const itemWrap = exEl("div", "ex-field");
      const itemLabel = exEl("label", "oe-label", "Which item");
      itemLabel.setAttribute("for", "ex-item");
      const itemSelect = exEl("select", "exchange-status-select");
      itemSelect.id = "ex-item";
      itemSelect.setAttribute("aria-label", "Which item");
      for (const it of items) {
        const opt = document.createElement("option");
        opt.value = String(it.index);
        opt.textContent = it.title + (it.variant_title ? " (" + it.variant_title + ")" : "");
        itemSelect.appendChild(opt);
      }
      itemSelect.addEventListener("change", () => {
        selectedIndex = Number(itemSelect.value);
        fillSizes();
      });
      itemWrap.appendChild(itemLabel);
      itemWrap.appendChild(itemSelect);
      container.appendChild(itemWrap);
    }

    fillSizes();
    sizeWrap.appendChild(sizeLabel);
    sizeWrap.appendChild(sizeSelect);
    container.appendChild(sizeWrap);

    // Start-anyway override: shown ONLY when the order is ineligible for an OVERRIDABLE reason
    // (outside the window / not delivered yet). A cancelled order returned above, so it never
    // reaches here. The server enforces this too, so the box is a guard, not the gate.
    let overrideBox = null;
    if (!data.eligible) {
      const ovWrap = exEl("label", "ex-override");
      overrideBox = document.createElement("input");
      overrideBox.type = "checkbox";
      overrideBox.id = "ex-override";
      ovWrap.appendChild(overrideBox);
      ovWrap.appendChild(document.createTextNode(
        " Start anyway (this order is not currently eligible for exchange)"));
      container.appendChild(ovWrap);
    }

    const status = exEl("div", "oe-status");
    const confirmBtn = exEl("button", "oe-save-btn", "Create exchange request");
    confirmBtn.type = "button";
    const cancelBtn = exEl("button", "oe-cancel-btn", "Cancel");
    cancelBtn.type = "button";
    const actions = exEl("div", "oe-actions");
    actions.appendChild(confirmBtn);
    actions.appendChild(cancelBtn);
    container.appendChild(actions);
    container.appendChild(status);

    cancelBtn.addEventListener("click", () => renderButton(container, ctx));

    confirmBtn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";
      const size = sizeSelect.value;
      if (!size) {
        status.textContent = "Choose an in-stock size.";
        status.className = "oe-status oe-error";
        return;
      }
      if (overrideBox && !overrideBox.checked) {
        status.textContent = "This order is not currently eligible for exchange. Tick \u201CStart anyway\u201D to proceed.";
        status.className = "oe-status oe-error";
        return;
      }
      if (!window.confirm("Create an exchange request to size " + size + "? No message is sent to the customer.")) return;
      confirmBtn.disabled = true;
      const payload = { thread_id: ctx.threadId, item_index: selectedIndex, size: size };
      if (overrideBox && overrideBox.checked) payload.override = true;
      try {
        const resp = await exRequest(dialogPath(ctx), "POST", payload);
        if (resp.ok) {
          status.textContent = "Exchange request created.";
          status.className = "oe-status oe-ok";
          ctx.reload();  // the new request shows in the Exchange section above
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

  // ----------------------------------------------------------------- public API

  // `order` is the mirror order dict from GET /admin/conversations/{id}; `ctx` supplies
  // { threadId, reload }. Renders the collapsed "Start exchange" button into #order-exchange-start.
  function render(order, ctx) {
    const container = document.getElementById("order-exchange-start");
    if (!container) return;
    container.style.display = "block";
    renderButton(container, { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload });
  }

  window.ExchangeStart = { render: render };
})();

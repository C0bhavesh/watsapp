// Editable Products + Amount panel (NEW feature) - kept OUT of chats.js so this edit code stays
// separate from the thread-list / order-display code. Exposes a single global `OrderItemsEdit`
// that chats.js's renderOrderDetail calls to render an "Edit items" control into #order-items-edit.
//
// Read-only display of the line items is still done by chats.js (from the local mirror). When the
// admin clicks "Edit items", a live GET /admin/orders/{name}/items fetches Shopify's current lines,
// each product's variants (for the size/colour swap picker) and the live total, so an edit never
// works from stale data. One POST /admin/orders/{name}/items applies the WHOLE edit atomically
// server-side (begin -> ops -> commit); the panel reports success only after that POST returns ok.
// No stock check anywhere (owner decision); the commit never notifies the customer.
"use strict";

(function () {
  function oieEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function oieRequest(path, method, body) {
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

  function itemsPath(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/items";
  }

  // ----------------------------------------------------------------- read-only entry

  function renderReadOnly(container, ctx) {
    container.innerHTML = "";
    const head = oieEl("div", "oe-section-head");
    head.appendChild(oieEl("h4", null, "Edit Products & Amount"));
    const editBtn = oieEl("button", "oe-edit-btn", "Edit items");
    editBtn.type = "button";
    head.appendChild(editBtn);
    container.appendChild(head);
    editBtn.addEventListener("click", () => enterEdit(container, ctx));
  }

  async function enterEdit(container, ctx) {
    container.innerHTML = "";
    container.appendChild(oieEl("div", "oe-loading", "Loading items from Shopify..."));
    let resp;
    try {
      resp = await oieRequest(
        itemsPath(ctx) + "?thread_id=" + encodeURIComponent(ctx.threadId), "GET");
    } catch (e) {
      container.innerHTML = "";
      container.appendChild(oieEl("div", "oe-error", e.message));
      return;
    }
    if (!resp.ok) {
      container.innerHTML = "";
      container.appendChild(oieEl("div", "oe-error", "Could not load the order from Shopify."));
      return;
    }
    renderForm(container, ctx, resp.data);
  }

  // ----------------------------------------------------------------- edit form

  function renderForm(container, ctx, details) {
    container.innerHTML = "";
    container.appendChild(oieEl("h4", null, "Edit Products & Amount"));

    if (details.editable === false) {
      container.appendChild(oieEl("div", "oe-error",
        "This order can no longer be edited (cancelled or dispatched)."));
      const back = oieEl("button", "oe-cancel-btn", "Close");
      back.type = "button";
      back.addEventListener("click", () => renderReadOnly(container, ctx));
      container.appendChild(back);
      return;
    }

    const lines = details.lines || [];
    const currentTotalStr = details.total_amount != null ? String(details.total_amount) : "";
    // True once the admin TYPES in the New-total field: from then on the field is theirs and the
    // live option-2 default never overwrites it (owner 2026-12-22). Clearing it re-enables auto.
    let totalManuallyEdited = false;
    // Per-line editing state: { select, qtyInput, line }.
    const lineControls = [];
    for (const line of lines) {
      const wrap = oieEl("div", "oie-line");
      wrap.appendChild(oieEl("div", "oie-line-title", line.title));
      const row = oieEl("div", "oie-row");

      const select = oieEl("select", "oie-select");
      const variants = line.variants && line.variants.length
        ? line.variants
        : [{ variant_id: line.variant_id, label: line.variant_title || line.variant_id }];
      let hasCurrent = false;
      for (const v of variants) {
        const opt = oieEl("option", null,
          v.label + (v.available === false ? " (out of stock)" : ""));
        opt.value = v.variant_id;
        if (v.variant_id === line.variant_id) { opt.selected = true; hasCurrent = true; }
        select.appendChild(opt);
      }
      if (!hasCurrent && line.variant_id) {
        const opt = oieEl("option", null, line.variant_title || line.variant_id);
        opt.value = line.variant_id;
        opt.selected = true;
        select.insertBefore(opt, select.firstChild);
      }
      select.addEventListener("change", refreshDefaultTotal);
      row.appendChild(select);

      const qty = oieEl("input", "oie-qty");
      qty.type = "number";
      qty.min = "0";
      qty.value = String(line.quantity);
      qty.setAttribute("aria-label", "Quantity for " + line.title);
      qty.addEventListener("input", refreshDefaultTotal);
      row.appendChild(qty);

      const remove = oieEl("button", "oie-remove", "Remove");
      remove.type = "button";
      remove.addEventListener("click", () => { qty.value = "0"; refreshDefaultTotal(); });
      row.appendChild(remove);

      wrap.appendChild(row);
      container.appendChild(wrap);
      lineControls.push({ select: select, qty: qty, line: line });
    }

    // --- Add product ---
    const added = []; // { product_id, variant_id, label, quantity }
    const addedBox = oieEl("div", "oie-added-box");
    function renderAdded() {
      addedBox.innerHTML = "";
      added.forEach((a, i) => {
        const row = oieEl("div", "oie-added", a.quantity + "x " + a.label + " ");
        const x = oieEl("button", "oie-chip-x", "\u00D7");
        x.type = "button";
        x.addEventListener("click", () => { added.splice(i, 1); renderAdded(); refreshDefaultTotal(); });
        row.appendChild(x);
        addedBox.appendChild(row);
      });
    }
    const addRow = oieEl("div", "oie-add-row");
    const searchInput = oieEl("input");
    searchInput.type = "text";
    searchInput.placeholder = "Add a product (search)";
    searchInput.setAttribute("aria-label", "Search products to add");
    const searchBtn = oieEl("button", "oe-add-btn", "Search");
    searchBtn.type = "button";
    addRow.appendChild(searchInput);
    addRow.appendChild(searchBtn);
    const results = oieEl("div", "oie-search-results");

    async function runSearch() {
      results.innerHTML = "";
      const q = searchInput.value.trim();
      if (!q) return;
      let resp;
      try {
        resp = await oieRequest("/admin/products/search?q=" + encodeURIComponent(q), "GET");
      } catch (e) { results.appendChild(oieEl("div", "oe-error", e.message)); return; }
      if (!resp.ok) { results.appendChild(oieEl("div", "oe-error", "Search failed.")); return; }
      const products = (resp.data && resp.data.products) || [];
      if (!products.length) { results.appendChild(oieEl("div", "oe-muted", "No products found.")); return; }
      for (const p of products) {
        for (const v of (p.variants || [])) {
          const label = p.title + " - " + v.label +
            (v.price ? " (" + v.price + ")" : "") +
            (v.available === false ? " [out of stock]" : "");
          const row = oieEl("div", "oie-search-result", label);
          row.addEventListener("click", () => {
            added.push({ product_id: p.product_id, variant_id: v.variant_id, label: p.title + " - " + v.label, quantity: 1, price: v.price });
            renderAdded();
            refreshDefaultTotal();
            results.innerHTML = "";
            searchInput.value = "";
          });
          results.appendChild(row);
        }
      }
    }
    searchBtn.addEventListener("click", runSearch);
    searchInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); runSearch(); } });

    container.appendChild(addRow);
    container.appendChild(results);
    container.appendChild(addedBox);
    renderAdded();

    // --- New total ---
    const totalRow = oieEl("div", "oie-total-row");
    totalRow.appendChild(oieEl("span", "oe-label", "New total:"));
    const totalInput = oieEl("input", "oie-qty");
    totalInput.type = "text";
    totalInput.style.width = "7rem";
    totalInput.value = currentTotalStr;
    totalInput.setAttribute("aria-label", "New order total");
    // Typing marks the field as the admin's own (auto-default stops). Clearing it re-enables the
    // auto default and repopulates it (a programmatic value set never fires "input", so the live
    // default below does not trip this flag).
    totalInput.addEventListener("input", () => {
      totalManuallyEdited = totalInput.value.trim() !== "";
      if (!totalManuallyEdited) refreshDefaultTotal();
    });
    totalRow.appendChild(totalInput);
    totalRow.appendChild(oieEl("span", "oe-muted", details.total_currency || ""));
    container.appendChild(totalRow);

    const status = oieEl("div", "oe-status");
    const saveBtn = oieEl("button", "oe-save-btn", "Review & save");
    saveBtn.type = "button";
    const cancelBtn = oieEl("button", "oe-cancel-btn", "Cancel");
    cancelBtn.type = "button";
    const actions = oieEl("div", "oe-actions");
    actions.appendChild(saveBtn);
    actions.appendChild(cancelBtn);
    container.appendChild(actions);
    container.appendChild(status);

    cancelBtn.addEventListener("click", () => ctx.reload());

    // The subtotal a line would contribute after the admin's edit: selected variant's price x qty.
    function lineProjected(lc, qty) {
      const variants = lc.line.variants || [];
      let price = null;
      for (const v of variants) { if (v.variant_id === lc.select.value) { price = v.price; break; } }
      if (price == null) price = lc.line.price_amount;
      const n = parseFloat(price);
      return isNaN(n) ? null : n * qty;
    }

    // Net change the current item edits make to the order: sum over lines of (new subtotal - old
    // subtotal) plus any added products. `known` is false if any price/qty could not be read.
    function computeItemDelta() {
      let delta = 0;
      let known = true;
      for (const lc of lineControls) {
        const newQty = parseInt(lc.qty.value, 10);
        if (isNaN(newQty) || newQty < 0) { known = false; continue; }
        const newSub = lineProjected(lc, newQty);
        const oldUnit = parseFloat(lc.line.price_amount);
        const oldSub = isNaN(oldUnit) ? null : oldUnit * lc.line.quantity;
        if (newSub == null || oldSub == null) known = false; else delta += newSub - oldSub;
      }
      for (const a of added) {
        const n = parseFloat(a.price);
        if (isNaN(n)) known = false; else delta += n * a.quantity;
      }
      return { delta: delta, known: known };
    }

    // Option 2 default (owner, 2026-12-22): keep the New-total field in step with the item edits.
    // When the items get PRICIER the field holds the CURRENT total (the server absorbs the rise with
    // a discount, so the customer is never silently charged more); when they get CHEAPER or stay
    // equal the field FOLLOWS the projected total (current + net item delta) so no "Price
    // adjustment" line is added. Never overwrites a total the admin typed themselves.
    function refreshDefaultTotal() {
      if (totalManuallyEdited) return;
      const cur = parseFloat(currentTotalStr);
      if (isNaN(cur)) return;
      const d = computeItemDelta();
      if (!d.known) return;
      totalInput.value = d.delta > 0.005 ? currentTotalStr : (cur + d.delta).toFixed(2);
    }

    saveBtn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";

      const line_edits = [];
      // Net change to the order from the item edits: sum of (new line subtotal - old line subtotal)
      // plus added products. Added to the REAL current total below so the projection is comparable
      // to the current total and the typed target (both include shipping/tax).
      let itemDelta = 0;
      let itemDeltaKnown = true;
      for (const lc of lineControls) {
        const newVariant = lc.select.value;
        const newQty = parseInt(lc.qty.value, 10);
        if (isNaN(newQty) || newQty < 0) {
          status.textContent = "Enter a valid quantity for " + lc.line.title + ".";
          status.className = "oe-status oe-error";
          return;
        }
        const newSub = lineProjected(lc, newQty);
        const oldUnit = parseFloat(lc.line.price_amount);
        const oldSub = isNaN(oldUnit) ? null : oldUnit * lc.line.quantity;
        if (newSub == null || oldSub == null) itemDeltaKnown = false;
        else itemDelta += newSub - oldSub;
        const swapped = newVariant && newVariant !== lc.line.variant_id;
        const qtyChanged = newQty !== lc.line.quantity;
        if (!swapped && !qtyChanged) continue;
        // Echo the variant the dialog SAW on this line so the server can reject a stale/replayed
        // edit (fix C) if the live order no longer holds it at this index.
        const edit = { line_index: lc.line.index, expected_variant_id: lc.line.variant_id, quantity: newQty };
        if (swapped) edit.new_variant_id = newVariant;
        line_edits.push(edit);
      }
      const additions = added.map((a) => ({
        product_id: a.product_id, variant_id: a.variant_id, quantity: a.quantity,
      }));
      for (const a of added) {
        const n = parseFloat(a.price);
        if (isNaN(n)) itemDeltaKnown = false; else itemDelta += n * a.quantity;
      }

      const payload = { thread_id: ctx.threadId };
      if (line_edits.length) payload.line_edits = line_edits;
      if (additions.length) payload.additions = additions;

      const newTotal = totalInput.value.trim();
      const hasItemChanges = line_edits.length > 0 || additions.length > 0;
      const currency = details.total_currency || "";
      const cur = parseFloat(currentTotalStr);
      // Projected final total = the real current total (incl. shipping/tax) + the net item delta,
      // so it is directly comparable to the current total and the typed target.
      const projected = (itemDeltaKnown && !isNaN(cur)) ? +(cur + itemDelta).toFixed(2) : null;
      const pricier = itemDeltaKnown && itemDelta > 0.005;

      // Option 2 (owner, 2026-12-22). Decide the target the server receives:
      //   manual  -> the admin typed their own total: honour it verbatim.
      //   held    -> items got PRICIER: send the CURRENT total so the server HOLDS it with a
      //              discount (the customer is never silently charged more).
      //   follows -> items got CHEAPER / equal: send NO target so the server adds no adjustment and
      //              the total simply follows the items (authoritative; no overcharge).
      let rule;
      let target = null;
      if (totalManuallyEdited && newTotal !== "") {
        rule = "manual"; target = newTotal;
      } else if (pricier) {
        rule = "held"; target = currentTotalStr;
      } else {
        rule = "follows"; target = null;
      }
      if (target != null && target !== "") {
        payload.target_total = target;
        if (target === currentTotalStr) payload.keep_total = true;
      }

      if (!hasItemChanges && payload.target_total == null) { ctx.reload(); return; }

      // Confirm step: state WHICH rule applied, plus the adjustment a manual target implies.
      const tgt = payload.target_total != null ? parseFloat(payload.target_total) : null;
      let summary = "Apply these changes to Shopify?";
      if (rule === "held") {
        summary += "\n\nTotal held at " + (currentTotalStr || "?") + " " + currency +
          " because the items got pricier (a discount absorbs the difference).";
      } else if (rule === "follows") {
        summary += "\n\nTotal follows the items: " +
          (projected != null ? projected.toFixed(2) : "?") + " " + currency + ".";
      } else {
        summary += "\n\nTotal: " + (currentTotalStr || "?") +
          (projected != null ? " -> items " + projected.toFixed(2) : "") +
          " -> target " + newTotal + " " + currency;
        if (tgt != null && projected != null) {
          const adj = +(tgt - projected).toFixed(2);
          if (Math.abs(adj) >= 0.01) {
            summary += "\nAdjustment: " + (adj < 0 ? "a discount of " : "a \"Price adjustment\" line of ") +
              Math.abs(adj).toFixed(2) + " " + currency;
          }
        }
      }
      // Big-change guard against the FINAL total the CUSTOMER pays: current (held), projected
      // (follows), or the typed target (manual). A >25% swing or a zero total needs an extra OK.
      const finalTotal = rule === "held" ? cur : (rule === "manual" ? tgt : projected);
      let bigChange = false;
      if (finalTotal != null && !isNaN(cur) && cur > 0 &&
          Math.abs(finalTotal - cur) > 0.25 * cur) bigChange = true;
      if (finalTotal === 0) bigChange = true;
      if (!window.confirm(summary)) return;
      if (bigChange && !window.confirm(
          "This is a large change to the order total" + (finalTotal === 0 ? " (new total is 0)" : "") +
          ". Are you sure?")) return;

      saveBtn.disabled = true;
      // After ANY committed response (ok or saved_unconfirmed) the panel reloads from Shopify's
      // truth, so Save is never left enabled on a now-stale payload (fix C). Save is only re-enabled
      // on a NON-committed error (so the admin can correct and retry the same payload).
      try {
        const resp = await oieRequest(itemsPath(ctx), "POST", payload);
        if (resp.ok) {
          if (resp.data && resp.data.saved_unconfirmed) {
            status.textContent = resp.data.note || "Saved to Shopify. Reloading...";
          } else {
            status.textContent = "Saved to Shopify. Reloading...";
          }
          status.className = "oe-status oe-ok";
          ctx.reload();
          return;
        }
        const d = resp.data || {};
        const msg = d.error || (d.detail && (d.detail.error || d.detail)) ||
          ("Request failed (" + resp.status + ").");
        status.textContent = typeof msg === "string" ? msg : JSON.stringify(msg);
        status.className = "oe-status oe-error";
        if (resp.status === 409) {
          // Stale/replayed or state changed underneath: the payload can never succeed as-is, so
          // force a reload instead of leaving Save armed on it.
          setTimeout(() => ctx.reload(), 1200);
          return;
        }
        saveBtn.disabled = false;
      } catch (e) {
        status.textContent = e.message;
        status.className = "oe-status oe-error";
        saveBtn.disabled = false;
      }
    });
  }

  // ----------------------------------------------------------------- public API

  // `order` is the mirror order dict from GET /admin/conversations/{id}; `ctx` supplies
  // { threadId, reload }. Renders the "Edit items" control into #order-items-edit.
  function render(order, ctx) {
    const container = document.getElementById("order-items-edit");
    if (!container) return;
    const fullCtx = { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload };
    renderReadOnly(container, fullCtx);
  }

  window.OrderItemsEdit = { render: render };
})();

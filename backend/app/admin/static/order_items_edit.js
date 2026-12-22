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
      row.appendChild(select);

      const qty = oieEl("input", "oie-qty");
      qty.type = "number";
      qty.min = "0";
      qty.value = String(line.quantity);
      qty.setAttribute("aria-label", "Quantity for " + line.title);
      row.appendChild(qty);

      const remove = oieEl("button", "oie-remove", "Remove");
      remove.type = "button";
      remove.addEventListener("click", () => { qty.value = "0"; });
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
        x.addEventListener("click", () => { added.splice(i, 1); renderAdded(); });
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
            added.push({ product_id: p.product_id, variant_id: v.variant_id, label: p.title + " - " + v.label, quantity: 1 });
            renderAdded();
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
    totalInput.value = details.total_amount != null ? String(details.total_amount) : "";
    totalInput.setAttribute("aria-label", "New order total");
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

    saveBtn.addEventListener("click", async () => {
      status.textContent = "";
      status.className = "oe-status";

      const line_edits = [];
      for (const lc of lineControls) {
        const newVariant = lc.select.value;
        const newQty = parseInt(lc.qty.value, 10);
        if (isNaN(newQty) || newQty < 0) {
          status.textContent = "Enter a valid quantity for " + lc.line.title + ".";
          status.className = "oe-status oe-error";
          return;
        }
        const swapped = newVariant && newVariant !== lc.line.variant_id;
        const qtyChanged = newQty !== lc.line.quantity;
        if (!swapped && !qtyChanged) continue;
        const edit = { line_index: lc.line.index, quantity: newQty };
        if (swapped) edit.new_variant_id = newVariant;
        line_edits.push(edit);
      }
      const additions = added.map((a) => ({
        product_id: a.product_id, variant_id: a.variant_id, quantity: a.quantity,
      }));
      const payload = { thread_id: ctx.threadId };
      if (line_edits.length) payload.line_edits = line_edits;
      if (additions.length) payload.additions = additions;
      const newTotal = totalInput.value.trim();
      const totalChanged = newTotal !== "" &&
        newTotal !== (details.total_amount != null ? String(details.total_amount) : "");
      if (totalChanged) payload.target_total = newTotal;

      if (!line_edits.length && !additions.length && !totalChanged) { ctx.reload(); return; }

      // Before/after confirm. The server recomputes the real delta; this is the admin's intent.
      let summary = "Apply these changes to Shopify?";
      if (totalChanged) {
        summary += "\n\nTotal: " + (details.total_amount || "?") + " -> " + newTotal +
          " " + (details.total_currency || "");
      }
      if (!window.confirm(summary)) return;

      saveBtn.disabled = true;
      try {
        const resp = await oieRequest(itemsPath(ctx), "POST", payload);
        if (resp.ok) {
          if (resp.data && resp.data.saved_unconfirmed) {
            status.textContent = resp.data.note || "Saved to Shopify. Reload to confirm.";
            status.className = "oe-status oe-ok";
            saveBtn.disabled = false;
            return;
          }
          let msg = "Saved to Shopify.";
          if (resp.data && resp.data.old_total != null && resp.data.new_total != null &&
              resp.data.old_total !== resp.data.new_total) {
            msg += " Total " + resp.data.old_total + " -> " + resp.data.new_total +
              " " + (resp.data.total_currency || "");
          }
          status.textContent = msg;
          status.className = "oe-status oe-ok";
          ctx.reload();
          return;
        }
        const d = resp.data || {};
        const msg = d.error || (d.detail && (d.detail.error || d.detail)) ||
          ("Request failed (" + resp.status + ").");
        status.textContent = typeof msg === "string" ? msg : JSON.stringify(msg);
        status.className = "oe-status oe-error";
      } catch (e) {
        status.textContent = e.message;
        status.className = "oe-status oe-error";
      } finally {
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

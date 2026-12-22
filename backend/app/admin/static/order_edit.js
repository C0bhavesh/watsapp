// Editable Order Details panel (sub-project A) - kept OUT of chats.js so the order-panel edit
// code stays separate from the thread-list / filter-chip code. Exposes a single global `OrderEdit`
// that chats.js's renderOrderDetail calls to render the Customer Details and Tags sections.
//
// Read-only display uses the order the thread endpoint already returned (the local mirror). When
// the admin clicks "Edit", a live GET /admin/orders/{name}/details fetches Shopify's current
// shipping address + tags to prefill the form, so an edit never writes stale data. All writes go
// to POST /admin/orders/{name}/details, which re-fetches + ownership-checks server-side; the panel
// reports success only after that POST returns ok.
"use strict";

(function () {
  function oeEl(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  async function oeRequest(path, method, body) {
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

  function detailsPath(ctx) {
    return "/admin/orders/" + encodeURIComponent(ctx.orderName) + "/details";
  }

  // The editable address fields, in panel order. `key` is the request/response field name.
  const ADDRESS_FIELDS = [
    { key: "name", label: "Name" },
    { key: "address1", label: "Address line 1" },
    { key: "address2", label: "Address line 2" },
    { key: "city", label: "City" },
    { key: "state", label: "State" },
    { key: "pincode", label: "Pincode" },
  ];

  // ----------------------------------------------------------------- Customer Details

  function renderCustomerReadOnly(container, order, ctx) {
    container.innerHTML = "";
    const head = oeEl("div", "oe-section-head");
    head.appendChild(oeEl("h4", null, "Customer Details"));
    const editBtn = oeEl("button", "oe-edit-btn", "Edit");
    editBtn.type = "button";
    head.appendChild(editBtn);
    container.appendChild(head);

    const rows = [
      ["Name", order.customer_name],
      ["Address", [order.address_line1, order.address_line2].filter(Boolean).join(", ")],
      ["City", order.city],
      ["State", order.state],
      ["Pincode", order.postal_code],
    ];
    for (const [label, value] of rows) {
      if (!value) continue;
      const row = oeEl("div", "order-field");
      row.innerHTML = "<span class='label'>" + label + ":</span> ";
      row.appendChild(document.createTextNode(value));
      container.appendChild(row);
    }
    // These read-only rows come from the last-synced mirror (the Shopify Customer record), which
    // can differ from the order's shipping address that Edit actually changes. Say so, so the
    // Name/address shown here is never mistaken for the live shipping values the form edits.
    container.appendChild(oeEl("div", "oe-muted oe-source-note",
      "Shown from the last sync; click Edit to load the live shipping details from Shopify."));
    editBtn.addEventListener("click", () => enterCustomerEdit(container, ctx));
  }

  async function enterCustomerEdit(container, ctx) {
    container.innerHTML = "";
    container.appendChild(oeEl("div", "oe-loading", "Loading address from Shopify..."));
    let resp;
    try {
      resp = await oeRequest(detailsPath(ctx) + "?thread_id=" + encodeURIComponent(ctx.threadId), "GET");
    } catch (e) {
      container.innerHTML = "";
      container.appendChild(oeEl("div", "oe-error", e.message));
      return;
    }
    if (!resp.ok) {
      container.innerHTML = "";
      container.appendChild(oeEl("div", "oe-error", "Could not load the order from Shopify."));
      return;
    }
    renderCustomerForm(container, ctx, resp.data);
  }

  function renderCustomerForm(container, ctx, details) {
    container.innerHTML = "";
    container.appendChild(oeEl("h4", null, "Edit Customer Details"));
    const addr = details.shipping_address || {};
    const inputs = {};
    const errorSlots = {};
    for (const f of ADDRESS_FIELDS) {
      const wrap = oeEl("div", "oe-field");
      const lab = oeEl("label", "oe-label", f.label);
      const input = oeEl("input", "oe-input");
      input.type = "text";
      input.value = addr[f.key] != null ? addr[f.key] : "";
      input.setAttribute("aria-label", f.label);
      lab.setAttribute("for", "oe-" + f.key);
      input.id = "oe-" + f.key;
      inputs[f.key] = input;
      const err = oeEl("div", "oe-field-error");
      errorSlots[f.key] = err;
      wrap.appendChild(lab);
      wrap.appendChild(input);
      wrap.appendChild(err);
      container.appendChild(wrap);
    }

    if (details.address_editable === false) {
      const note = oeEl("div", "oe-error",
        "This order can no longer have its address changed (cancelled or dispatched).");
      container.appendChild(note);
    }

    const status = oeEl("div", "oe-status");
    const saveBtn = oeEl("button", "oe-save-btn", "Save");
    saveBtn.type = "button";
    saveBtn.disabled = details.address_editable === false;
    const cancelBtn = oeEl("button", "oe-cancel-btn", "Cancel");
    cancelBtn.type = "button";
    const actions = oeEl("div", "oe-actions");
    actions.appendChild(saveBtn);
    actions.appendChild(cancelBtn);
    container.appendChild(actions);
    container.appendChild(status);

    cancelBtn.addEventListener("click", () => ctx.reload());

    saveBtn.addEventListener("click", async () => {
      for (const k in errorSlots) errorSlots[k].textContent = "";
      status.textContent = "";
      status.className = "oe-status";
      if (!window.confirm("Save these address changes to Shopify?")) return;
      const payload = { thread_id: ctx.threadId };
      // Send ONLY fields whose value differs from the live prefill. A field posted back unchanged
      // (e.g. the prefilled multi-word Name) must not be rewritten -- the server also guards this,
      // but omitting it here keeps the request honest about what the admin actually changed.
      let changedCount = 0;
      for (const f of ADDRESS_FIELDS) {
        const live = addr[f.key] != null ? String(addr[f.key]) : "";
        const now = inputs[f.key].value;
        if (now.trim() !== live.trim()) { payload[f.key] = now; changedCount++; }
      }
      if (changedCount === 0) { ctx.reload(); return; }
      saveBtn.disabled = true;
      try {
        const resp = await oeRequest(detailsPath(ctx), "POST", payload);
        if (resp.ok) {
          if (resp.data && resp.data.saved_unconfirmed) {
            status.textContent = resp.data.note || "Saved to Shopify. Reload to confirm.";
            status.className = "oe-status oe-ok";
            saveBtn.disabled = false;
            return;
          }
          status.textContent = "Saved to Shopify.";
          status.className = "oe-status oe-ok";
          ctx.reload();
          return;
        }
        if (resp.status === 422 && resp.data && resp.data.detail && resp.data.detail.field_errors) {
          const fe = resp.data.detail.field_errors;
          for (const k in fe) if (errorSlots[k]) errorSlots[k].textContent = fe[k];
          status.textContent = "Please fix the highlighted fields.";
          status.className = "oe-status oe-error";
        } else if (resp.status === 409) {
          status.textContent = (resp.data && resp.data.detail) || "This order cannot be edited.";
          status.className = "oe-status oe-error";
        } else {
          const msg = (resp.data && (resp.data.error ||
            (resp.data.detail && (resp.data.detail.error || resp.data.detail)))) ||
            ("Request failed (" + resp.status + ").");
          status.textContent = typeof msg === "string" ? msg : JSON.stringify(msg);
          status.className = "oe-status oe-error";
        }
      } catch (e) {
        status.textContent = e.message;
        status.className = "oe-status oe-error";
      } finally {
        saveBtn.disabled = details.address_editable === false;
      }
    });
  }

  // ----------------------------------------------------------------- Tags

  function renderTagsReadOnly(container, order, ctx) {
    container.innerHTML = "";
    const head = oeEl("div", "oe-section-head");
    head.appendChild(oeEl("h4", null, "Tags"));
    const editBtn = oeEl("button", "oe-edit-btn", "Edit");
    editBtn.type = "button";
    head.appendChild(editBtn);
    container.appendChild(head);

    const chips = oeEl("div", "oe-chips");
    const tags = order.tags || [];
    if (!tags.length) {
      chips.appendChild(oeEl("span", "oe-muted", "No tags"));
    } else {
      for (const t of tags) chips.appendChild(oeEl("span", "oe-chip", t));
    }
    container.appendChild(chips);
    editBtn.addEventListener("click", () => enterTagsEdit(container, ctx));
  }

  async function enterTagsEdit(container, ctx) {
    container.innerHTML = "";
    container.appendChild(oeEl("div", "oe-loading", "Loading tags from Shopify..."));
    let resp;
    try {
      resp = await oeRequest(detailsPath(ctx) + "?thread_id=" + encodeURIComponent(ctx.threadId), "GET");
    } catch (e) {
      container.innerHTML = "";
      container.appendChild(oeEl("div", "oe-error", e.message));
      return;
    }
    if (!resp.ok) {
      container.innerHTML = "";
      container.appendChild(oeEl("div", "oe-error", "Could not load the order from Shopify."));
      return;
    }
    renderTagsForm(container, ctx, resp.data);
  }

  function renderTagsForm(container, ctx, details) {
    container.innerHTML = "";
    container.appendChild(oeEl("h4", null, "Edit Tags"));

    const liveTags = (details.tags || []).slice();
    const systemSet = new Set((details.system_tags || []).map((t) => t.toLowerCase().trim()));
    // Free tags the admin can remove; locked tags are shown but not removable.
    const removed = new Set();
    const added = [];

    const chips = oeEl("div", "oe-chips");
    function isLocked(t) { return systemSet.has(String(t).toLowerCase().trim()); }

    function renderChips() {
      chips.innerHTML = "";
      for (const t of liveTags) {
        const chip = oeEl("span", "oe-chip" + (isLocked(t) ? " oe-chip-locked" : ""));
        if (isLocked(t)) {
          chip.appendChild(oeEl("span", "oe-lock", "\uD83D\uDD12"));
          chip.appendChild(document.createTextNode(" " + t));
          chip.title = "Bot-managed tag - cannot be changed here";
        } else if (removed.has(t)) {
          chip.classList.add("oe-chip-removed");
          chip.textContent = t + " ";
          const undo = oeEl("button", "oe-chip-x", "undo");
          undo.type = "button";
          undo.addEventListener("click", () => { removed.delete(t); renderChips(); });
          chip.appendChild(undo);
        } else {
          chip.textContent = t + " ";
          const x = oeEl("button", "oe-chip-x", "\u00D7");
          x.type = "button";
          x.title = "Remove tag";
          x.addEventListener("click", () => { removed.add(t); renderChips(); });
          chip.appendChild(x);
        }
        chips.appendChild(chip);
      }
      for (const t of added) {
        const chip = oeEl("span", "oe-chip oe-chip-new");
        chip.textContent = t + " ";
        const x = oeEl("button", "oe-chip-x", "\u00D7");
        x.type = "button";
        x.addEventListener("click", () => { added.splice(added.indexOf(t), 1); renderChips(); });
        chip.appendChild(x);
        chips.appendChild(chip);
      }
    }
    renderChips();
    container.appendChild(chips);

    const addWrap = oeEl("div", "oe-field");
    const addInput = oeEl("input", "oe-input");
    addInput.type = "text";
    addInput.placeholder = "Add a tag";
    addInput.setAttribute("aria-label", "Add a tag");
    const addBtn = oeEl("button", "oe-add-btn", "Add");
    addBtn.type = "button";
    addWrap.appendChild(addInput);
    addWrap.appendChild(addBtn);
    container.appendChild(addWrap);

    const status = oeEl("div", "oe-status");

    function addTag() {
      const v = addInput.value.trim();
      if (!v) return;
      if (isLocked(v)) {
        status.textContent = "That is a bot-managed tag and cannot be added here.";
        status.className = "oe-status oe-error";
        return;
      }
      const lower = v.toLowerCase();
      const exists = liveTags.some((t) => t.toLowerCase() === lower) ||
        added.some((t) => t.toLowerCase() === lower);
      if (!exists) added.push(v);
      addInput.value = "";
      status.textContent = "";
      status.className = "oe-status";
      renderChips();
    }
    addBtn.addEventListener("click", addTag);
    addInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addTag(); } });

    const saveBtn = oeEl("button", "oe-save-btn", "Save");
    saveBtn.type = "button";
    const cancelBtn = oeEl("button", "oe-cancel-btn", "Cancel");
    cancelBtn.type = "button";
    const actions = oeEl("div", "oe-actions");
    actions.appendChild(saveBtn);
    actions.appendChild(cancelBtn);
    container.appendChild(actions);
    container.appendChild(status);

    cancelBtn.addEventListener("click", () => ctx.reload());

    saveBtn.addEventListener("click", async () => {
      const removeList = Array.from(removed);
      if (!added.length && !removeList.length) { ctx.reload(); return; }
      status.textContent = "";
      status.className = "oe-status";
      if (!window.confirm("Save these tag changes to Shopify?")) return;
      saveBtn.disabled = true;
      try {
        const resp = await oeRequest(detailsPath(ctx), "POST",
          { thread_id: ctx.threadId, add_tags: added, remove_tags: removeList });
        if (resp.ok) {
          if (resp.data && resp.data.saved_unconfirmed) {
            status.textContent = resp.data.note || "Saved to Shopify. Reload to confirm.";
            status.className = "oe-status oe-ok";
            saveBtn.disabled = false;
            return;
          }
          status.textContent = "Saved to Shopify."; status.className = "oe-status oe-ok"; ctx.reload(); return;
        }
        const d = resp.data || {};
        const msg = d.error || (d.detail && (d.detail.error || d.detail)) || ("Request failed (" + resp.status + ").");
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
  // { threadId, reload }. Renders both editable sections into their containers.
  function render(order, ctx) {
    const fullCtx = { threadId: ctx.threadId, orderName: order.order_name, reload: ctx.reload };
    const customer = document.getElementById("order-customer");
    const tags = document.getElementById("order-tags");
    if (customer) renderCustomerReadOnly(customer, order, fullCtx);
    if (tags) renderTagsReadOnly(tags, order, fullCtx);
  }

  window.OrderEdit = { render: render };
})();

// Dedicated WhatsApp-style chat page - standalone, no shared state with admin.js.
"use strict";

function el(id) { return document.getElementById(id); }

async function api(path, method = "GET", body = null) {
  const opts = { method, credentials: "same-origin" };
  if (method !== "GET") {
    // A bodyless POST sends no Content-Length, which Vercel's edge rejects with a 411 before the
    // request reaches the app. Default to an empty JSON body so the edge lets it through even when
    // the caller has nothing to send; a caller with real data passes it via `body`.
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(body === null ? {} : body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401) {
    window.location.href = "/admin/ui/";
    throw new Error("not authenticated");
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* non-JSON */ }
  if (!res.ok) {
    // Most endpoints return {"detail": ...} (a string or, for validation errors, an object -> keep
    // JSON.stringify); the manual-reply send endpoint instead returns {"ok": false, "error": "..."}
    // (always a plain string) on a 502/503, so prefer data.error as a plain-string fallback.
    let detail = res.status;
    if (data && data.detail) {
      detail = JSON.stringify(data.detail);
    } else if (data && data.error) {
      detail = data.error;
    }
    throw new Error("Request failed: " + detail);
  }
  return data;
}

let currentThreadId = null;
let currentPhone = null;
let currentOrder = null; // the order the header bar is showing (null: none / not loaded yet)
let currentOrders = [];
// Manual "Start return" feature switch (security M2), mirrored from the thread-detail response.
// Default false so the button stays hidden until the server confirms the switch is ON.
let returnButtonEnabled = false;
// Tracks whether the currently-loaded thread is still inside the 24h reply window. Set by
// loadThread; read by the send handler's finally so it re-enables Send only when a reply is allowed.
let replyWithinWindow = false;

const STATUS_LABELS = {
  suppressed: "Not delivered — skipped by send policy",
  failed: "Failed to send",
  undeliverable: "Undeliverable",
  queued: "Queued",
};

// A template resend's success outcome (Finding 4): "sent" closes the dialog; any other outcome is
// NOT delivered, so we keep the dialog open and say so rather than closing as if it went out.
const TEMPLATE_STATUS_NOTES = {
  queued: "Queued — send mode is off. It will go out when sending is enabled.",
  suppressed: "Withheld by send policy (shadow/allowlist mode) — not delivered.",
};

function formatBubbleTime(isoTimestamp) {
  if (!isoTimestamp) return "";
  const d = new Date(isoTimestamp);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12: true })
    .toLowerCase();
}

function formatBubbleDate(isoTimestamp) {
  if (!isoTimestamp) return "";
  const d = new Date(isoTimestamp);
  if (Number.isNaN(d.getTime())) return "";
  const day = String(d.getDate()).padStart(2, "0");
  const month = String(d.getMonth() + 1).padStart(2, "0");
  return day + "/" + month + "/" + d.getFullYear();
}

const REPLY_WINDOW_MS = 24 * 60 * 60 * 1000;

const EMOJI_LIST = [
  "😀", "😂", "😊", "😍", "🙏", "👍", "👎", "🙌",
  "🎉", "❤️", "🔥", "✅", "❌", "⏳", "📦", "🚚",
  "😢", "😡", "🤔", "😅", "🙂", "😎", "💯", "🤝",
  "📞", "📍", "💳", "🛍️", "⭐", "🙁", "👋", "🎁",
];

function buildEmojiPopup() {
  const popup = el("emoji-popup");
  popup.innerHTML = "";
  for (const emoji of EMOJI_LIST) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = emoji;
    btn.addEventListener("click", () => insertAtCursor(el("reply-input"), emoji));
    popup.appendChild(btn);
  }
}

function insertAtCursor(input, text) {
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? input.value.length;
  input.value = input.value.slice(0, start) + text + input.value.slice(end);
  const newPos = start + text.length;
  input.focus();
  input.setSelectionRange(newPos, newPos);
  input.dispatchEvent(new Event("input"));
}

buildEmojiPopup();

const REPLY_INPUT_MAX_HEIGHT = 220; // px -- matches chats.html's #reply-input max-height (~10 lines)

function autoGrowReplyInput() {
  const input = el("reply-input");
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, REPLY_INPUT_MAX_HEIGHT) + "px";
  input.style.overflowY = input.scrollHeight > REPLY_INPUT_MAX_HEIGHT ? "auto" : "hidden";
}

el("emoji-btn").addEventListener("click", () => {
  const popup = el("emoji-popup");
  popup.style.display = popup.style.display === "none" ? "grid" : "none";
});

document.addEventListener("click", (e) => {
  const popup = el("emoji-popup");
  if (popup.style.display === "none") return;
  if (e.target === el("emoji-btn") || popup.contains(e.target)) return;
  popup.style.display = "none";
});

function closeTemplateDialog() {
  el("template-dialog").style.display = "none";
}

function renderTemplateFieldForm(orderName, tmpl) {
  const body = el("template-dialog-body");
  body.innerHTML = "";
  const back = document.createElement("button");
  back.type = "button";
  back.textContent = "← Back";
  back.addEventListener("click", () => openTemplateDialog());
  body.appendChild(back);

  const heading = document.createElement("div");
  heading.className = "template-order-heading";
  heading.textContent = tmpl.label + " — " + orderName;
  body.appendChild(heading);

  const inputs = {};
  for (const field of tmpl.fields) {
    const row = document.createElement("div");
    row.className = "template-field-row";
    const label = document.createElement("label");
    label.textContent = field.label;
    const input = document.createElement("input");
    input.type = "text";
    input.value = field.value || "";
    // Finding 3: the server pins order_id to the resolved order name regardless of what is
    // submitted, so show it read-only rather than as an editable field that is silently overridden.
    if (field.read_only) input.disabled = true;
    inputs[field.key] = input;
    row.appendChild(label);
    row.appendChild(input);
    body.appendChild(row);
  }

  const sendBtn = document.createElement("button");
  sendBtn.id = "template-send-btn";
  sendBtn.type = "button";
  sendBtn.textContent = "Send";
  // Finding 2: the template dialog is a full-viewport overlay, so the error must land INSIDE it
  // (a previous version wrote to #reply-status, which sits BEHIND the modal and was invisible).
  const templateStatus = document.createElement("div");
  templateStatus.id = "template-status";
  templateStatus.className = "template-status";
  sendBtn.addEventListener("click", async () => {
    if (currentThreadId === null) return;
    sendBtn.disabled = true;
    templateStatus.textContent = "";
    const values = {};
    for (const key in inputs) values[key] = inputs[key].value;
    try {
      const result = await api(
        "/admin/conversations/" + encodeURIComponent(currentThreadId) + "/templates",
        "POST",
        { order_name: orderName, template: tmpl.key, values }
      );
      await loadThread(currentThreadId, currentPhone);
      const sendStatus = result && result.status;
      if (sendStatus && sendStatus !== "sent") {
        // Enqueued or withheld, not delivered: keep the dialog open, say so, and leave Send
        // disabled -- the row is already queued, a second click would double-send (Finding 4).
        templateStatus.textContent =
          TEMPLATE_STATUS_NOTES[sendStatus] || ("Not sent: " + sendStatus);
      } else {
        closeTemplateDialog();
      }
    } catch (e) {
      // Finding 2: show the failure in the dialog, and relabel to "Retry" so an accidental
      // second click cannot silently fire a duplicate send -- retrying is now a deliberately
      // different action, and a rapid double-click is already blocked by the disable-on-start.
      templateStatus.textContent = e.message;
      sendBtn.textContent = "Retry";
      sendBtn.disabled = false;
    }
  });
  body.appendChild(sendBtn);
  body.appendChild(templateStatus);
}

function renderTemplatePickList(data) {
  const body = el("template-dialog-body");
  body.innerHTML = "";
  if (!data.orders.length) {
    body.textContent = "No orders found for this customer.";
    return;
  }

  // One <option> per order; data.orders is already most-recent-first from the API,
  // so option 0 (pre-selected) is the newest order -- no extra sorting needed.
  const select = document.createElement("select");
  select.className = "template-order-select";
  data.orders.forEach((orderEntry, index) => {
    const option = document.createElement("option");
    option.value = String(index);
    option.textContent = orderEntry.order_name;
    select.appendChild(option);
  });
  body.appendChild(select);

  const list = document.createElement("div");
  list.className = "template-pick-list";
  body.appendChild(list);

  // Re-render only the list container for the selected order; all orders' templates
  // are already in `data`, so switching orders needs no extra network call.
  function renderTemplatesFor(index) {
    const orderEntry = data.orders[index];
    list.innerHTML = "";
    if (!orderEntry.templates.length) {
      list.textContent = "No templates available for this order.";
      return;
    }
    for (const tmpl of orderEntry.templates) {
      const row = document.createElement("div");
      row.className = "template-pick-row";
      row.textContent = tmpl.label;
      row.addEventListener("click", () => renderTemplateFieldForm(orderEntry.order_name, tmpl));
      list.appendChild(row);
    }
  }

  select.addEventListener("change", () => renderTemplatesFor(Number(select.value)));
  renderTemplatesFor(0);
}

async function openTemplateDialog() {
  if (currentThreadId === null) return;
  el("template-dialog").style.display = "flex";
  el("template-dialog-body").textContent = "Loading…";
  try {
    const data = await api(
      "/admin/conversations/" + encodeURIComponent(currentThreadId) + "/templates"
    );
    renderTemplatePickList(data);
  } catch (e) {
    el("template-dialog-body").textContent = e.message;
  }
}

el("template-btn").addEventListener("click", openTemplateDialog);
el("template-dialog-close").addEventListener("click", closeTemplateDialog);

function lastCustomerMessageAt(entries) {
  for (let i = entries.length - 1; i >= 0; i--) {
    if (entries[i].type === "customer_message") return new Date(entries[i].timestamp);
  }
  return null;
}

function renderDeliveryMark(entry) {
  // A tick makes sense for a template_sent entry that actually went out (status "sent"), for
  // any ai_reply entry (which carries no status field to gate on), or for a template_sent stuck
  // in "processing" (which shows a clock icon instead of the tick).
  const eligible =
    entry.type === "ai_reply" ||
    (entry.type === "template_sent" && (entry.status === "sent" || entry.status === "processing"));
  if (!eligible) return null;
  const mark = document.createElement("span");
  mark.className = "delivery-mark";
  if (entry.status === "processing") {
    mark.textContent = "⏱";
    mark.classList.add("delivery-mark-processing");
  } else if (entry.delivery_status === "failed") {
    mark.textContent = "!";
    mark.classList.add("delivery-mark-failed");
  } else if (entry.delivery_status === "read") {
    mark.textContent = "✓✓";
    mark.classList.add("delivery-mark-read");
  } else if (entry.delivery_status === "delivered") {
    mark.textContent = "✓✓";
    mark.classList.add("delivery-mark-delivered");
  } else {
    mark.textContent = "✓";
    mark.classList.add("delivery-mark-sent");
  }
  return mark;
}

function renderBubble(entry) {
  const div = document.createElement("div");
  const side =
    entry.type === "customer_message" || entry.type === "customer_image"
      ? "bubble-in"
      : "bubble-out";
  div.className = "bubble " + side;
  if (entry.type === "ai_reply" && entry.sender === "admin") div.classList.add("bubble-admin");
  const label = document.createElement("div");
  label.className = "bubble-label";
  label.textContent =
    entry.type === "ai_reply" && entry.sender === "admin" ? "you" : entry.type.replace("_", " ");
  const ts = document.createElement("div");
  ts.className = "bubble-ts";
  ts.textContent = formatBubbleTime(entry.timestamp);
  const mark = renderDeliveryMark(entry);
  if (mark) ts.appendChild(mark);
  div.appendChild(label);
  if (entry.type === "customer_image") {
    const img = document.createElement("img");
    img.className = "bubble-image";
    img.src = "/admin/conversations/" + currentThreadId + "/images/" + entry.image_id;
    img.alt = "customer photo";
    div.appendChild(img);
  } else {
    if (entry.type === "template_sent" && entry.header) {
      div.appendChild(renderTemplateHeader(entry.header));
    }
    const text = document.createElement("div");
    WaFormat.renderWhatsAppText(text, entry.text);
    div.appendChild(text);
    if (entry.type === "template_sent" && entry.footer) {
      const footer = document.createElement("div");
      footer.className = "tmpl-footer";
      footer.textContent = entry.footer;
      div.appendChild(footer);
    }
    if (entry.type === "template_sent" && Array.isArray(entry.buttons) && entry.buttons.length) {
      const row = document.createElement("div");
      row.className = "tmpl-buttons";
      for (const label of entry.buttons) {
        const pill = document.createElement("span");
        pill.className = "tmpl-button";
        pill.textContent = label;
        row.appendChild(pill);
      }
      div.appendChild(row);
    }
  }
  if (entry.status && entry.status !== "sent" && entry.status !== "processing") {
    const status = document.createElement("div");
    status.className = "bubble-status";
    if (
      entry.status === "failed" ||
      entry.status === "undeliverable" ||
      entry.status === "suppressed"
    ) {
      status.classList.add("bubble-status-error");
    }
    status.textContent = STATUS_LABELS[entry.status] || entry.status;
    div.appendChild(status);
  }
  div.appendChild(ts);
  return div;
}

function renderTemplateHeader(header) {
  if (header.format === "IMAGE") {
    if (isRenderableImage(header.image_url)) {
      const img = document.createElement("img");
      img.className = "tmpl-header-img";
      img.referrerPolicy = "no-referrer";
      img.loading = "lazy";
      img.alt = "product photo";
      img.src = header.image_url;
      return img;
    }
    const ph = document.createElement("div");
    ph.className = "tmpl-header-placeholder";
    ph.textContent = "Product photo";
    return ph;
  }
  const textHeader = document.createElement("div");
  textHeader.className = "tmpl-header-text";
  textHeader.textContent = header.text || "";
  return textHeader;
}

function isRenderableImage(url) {
  return WaFormat.isAllowedImageUrl(url);
}

function renderDateDivider(dateLabel) {
  const div = document.createElement("div");
  div.className = "date-divider";
  div.textContent = dateLabel;
  return div;
}

function renderOrderDetail(order) {
  currentOrder = order;
  ChatBar.render(currentThreadMeta(), order);
  el("order-number").textContent = order.order_name;

  // Customer Details + Tags are rendered (and made editable) by order_edit.js at the end of this
  // function, into #order-customer and #order-tags. Kept there so the edit code stays isolated.

  const productsContainer = el("order-products");
  productsContainer.innerHTML = "";
  const items = order.line_items || [];
  if (items.length) {
    const heading = document.createElement("h4");
    heading.textContent = "Products";
    productsContainer.appendChild(heading);
    for (const li of items) {
      const row = document.createElement("div");
      row.className = "product-row";
      let text = li.quantity + "× " + li.title;
      if (li.variant_title) text += " (" + li.variant_title + ")";
      if (li.price_amount) text += " — " + li.price_amount + " " + (li.price_currency || "");
      row.textContent = text;
      productsContainer.appendChild(row);
    }
  }

  const container = el("order-detail");
  container.innerHTML = "";
  const fulfillHeading = document.createElement("h4");
  fulfillHeading.textContent = "Fulfillment Details";
  container.appendChild(fulfillHeading);
  // Amount shows the order total, plus the COD balance still due on delivery when the backend
  // surfaced one (partial-COD: an advance paid online, the rest due at delivery). amount_due_on_
  // delivery is null for prepaid, fully-unpaid COD and any missing/zero outstanding -> plain total.
  let amountText = "-";
  if (order.total_amount) {
    const currency = order.total_currency || "";
    amountText = order.total_amount + " " + currency;
    if (order.amount_due_on_delivery) {
      amountText += " (" + order.amount_due_on_delivery + " " + currency + " due on delivery)";
    }
  }
  const fields = [
    ["Payment status", order.financial_status || "-"],
    ["Fulfillment", order.fulfillment_status || "not dispatched"],
    ["Cancelled", order.cancelled_at ? "yes" : "no"],
    ["Payment", order.is_cod ? "COD" : "prepaid"],
    ["Amount", amountText],
    ["Courier", order.tracking_company || "-"],
    ["Tracking #", order.tracking_number || "-"],
  ];
  const parcels = order.fulfillments || [];
  parcels.forEach((f, i) => {
    const suffix = parcels.length > 1 ? " (" + (i + 1) + ")" : "";
    fields.push(["Tracking status" + suffix, TrackingLabel.trackingStatusLabel(f)]);
    fields.push(["Last checked" + suffix, TrackingLabel.relativeTime(f.tracking_checked_at, Date.now())]);
  });
  for (const [label, value] of fields) {
    const row = document.createElement("div");
    row.className = "order-field";
    row.innerHTML = "<span class='label'>" + label + ":</span> ";
    row.appendChild(document.createTextNode(value));
    container.appendChild(row);
  }
  if (order.tracking_url && /^https?:\/\//i.test(order.tracking_url)) {
    const link = document.createElement("a");
    link.href = order.tracking_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = order.tracking_url;
    link.style.fontSize = ".75rem";
    link.style.wordBreak = "break-all";
    container.appendChild(link);
  }

  renderExchangeDetail(order);

  // Editable Customer Details + Tags (order_edit.js). Guarded so a missing script never breaks
  // the rest of the panel. reload re-fetches the thread so the panel re-renders Shopify's truth.
  if (window.OrderEdit) {
    window.OrderEdit.render(order, {
      threadId: currentThreadId,
      reload: () => loadThread(currentThreadId, currentPhone),
    });
  }

  // Manual "Start exchange" action (exchange_start.js). Guarded like OrderEdit so a missing script
  // never breaks the rest of the panel.
  if (window.ExchangeStart) {
    window.ExchangeStart.render(order, {
      threadId: currentThreadId,
      reload: () => loadThread(currentThreadId, currentPhone),
    });
  }

  // Manual "Start return" action (return_start.js, sub-project C). Guarded like the others; the
  // module itself only renders the button for a delivered, non-cancelled order AND only when the
  // server-side return_button switch is ON (security M2, default OFF -> button hidden).
  if (window.ReturnStart) {
    window.ReturnStart.render(order, {
      threadId: currentThreadId,
      enabled: returnButtonEnabled,
      reload: () => loadThread(currentThreadId, currentPhone),
    });
  }

  // Admin Order Details write actions (order_fulfil.js / order_paid.js / order_cancel.js). Each is
  // guarded like OrderEdit so a missing script never breaks the rest of the panel; each re-fetches
  // + ownership-checks + re-validates the order server-side and reloads the thread on success.
  const actionCtx = {
    threadId: currentThreadId,
    reload: () => loadThread(currentThreadId, currentPhone),
  };
  if (window.OrderFulfil) window.OrderFulfil.render(order, actionCtx);
  if (window.OrderPaid) window.OrderPaid.render(order, actionCtx);
  if (window.OrderCancel) window.OrderCancel.render(order, actionCtx);

  // Editable Products + Amount (order_items_edit.js). Guarded like the others so a missing script
  // never breaks the panel. reload re-fetches the thread so the panel re-renders Shopify's truth.
  if (window.OrderItemsEdit) {
    window.OrderItemsEdit.render(order, {
      threadId: currentThreadId,
      reload: () => loadThread(currentThreadId, currentPhone),
    });
  }
}

// The 6 fixed stages of ExchangeStatus (app/core/exchange_models.py) -- no courier/QC
// integration exists, so this is the only place either field advances (via POST /admin/exchanges/{id}).
const EXCHANGE_STATUSES = [
  "requested", "return_picked_up", "qc_passed", "qc_failed",
  "replacement_dispatched", "delivered",
];

function renderExchangeDetail(order) {
  const container = el("order-exchange");
  container.innerHTML = "";
  if (!order.exchange) {
    container.style.display = "none";
    return;
  }
  container.style.display = "block";
  const heading = document.createElement("h4");
  heading.textContent = "Exchange";
  container.appendChild(heading);

  const infoFields = [
    ["Requested size", order.exchange.requested_size],
    // requested_at is a raw ISO-8601 timestamp -- formatBubbleDate is this file's existing
    // convention for rendering an ISO timestamp as a readable date (used for the chat date dividers).
    ["Requested on", formatBubbleDate(order.exchange.requested_at)],
  ];
  for (const [label, value] of infoFields) {
    if (!value) continue;
    const row = document.createElement("div");
    row.className = "order-field";
    row.innerHTML = "<span class='label'>" + label + ":</span> ";
    row.appendChild(document.createTextNode(value));
    container.appendChild(row);
  }

  const statusSelect = document.createElement("select");
  statusSelect.className = "exchange-status-select";
  for (const s of EXCHANGE_STATUSES) {
    const opt = document.createElement("option");
    opt.value = s;
    opt.textContent = s.replace(/_/g, " ");
    if (s === order.exchange.status) opt.selected = true;
    statusSelect.appendChild(opt);
  }
  container.appendChild(statusSelect);

  const trackingLabel = document.createElement("div");
  trackingLabel.className = "order-field";
  trackingLabel.innerHTML = "<span class='label'>Return tracking URL:</span>";
  container.appendChild(trackingLabel);

  const trackingInput = document.createElement("input");
  trackingInput.type = "text";
  trackingInput.className = "exchange-tracking-input";
  trackingInput.placeholder = "Return tracking URL";
  trackingInput.title = "Return tracking URL";
  trackingInput.setAttribute("aria-label", "Return tracking URL");
  trackingInput.value = order.exchange.return_tracking_url || "";
  container.appendChild(trackingInput);

  const replacementTrackingLabel = document.createElement("div");
  replacementTrackingLabel.className = "order-field";
  replacementTrackingLabel.innerHTML = "<span class='label'>Replacement order tracking URL:</span>";
  container.appendChild(replacementTrackingLabel);

  const replacementTrackingInput = document.createElement("input");
  replacementTrackingInput.type = "text";
  replacementTrackingInput.className = "exchange-tracking-input";
  replacementTrackingInput.placeholder = "Replacement order tracking URL";
  replacementTrackingInput.title = "Replacement order tracking URL";
  replacementTrackingInput.setAttribute("aria-label", "Replacement order tracking URL");
  replacementTrackingInput.value = order.exchange.replacement_tracking_url || "";
  container.appendChild(replacementTrackingInput);

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "exchange-save-btn";
  saveBtn.textContent = "Save";
  const saveStatus = document.createElement("div");
  saveStatus.className = "exchange-status-msg";
  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    saveStatus.textContent = "";
    try {
      await api("/admin/exchanges/" + encodeURIComponent(order.exchange.id), "POST", {
        status: statusSelect.value,
        return_tracking_url: trackingInput.value || null,
        replacement_tracking_url: replacementTrackingInput.value || null,
      });
    } catch (e) {
      // Mirrors reply-status/template-status: empty on success, error text on failure.
      saveStatus.textContent = e.message;
    } finally {
      saveBtn.disabled = false;
    }
  });
  container.appendChild(saveBtn);
  container.appendChild(saveStatus);
}

function currentThreadMeta() {
  return allThreads.find((t) => t.thread_id === currentThreadId) || { phone: currentPhone };
}

// Re-draws the header bar from what is already loaded (no refetch). Used when the list poll
// changes the open thread's row fields (order_state, exchange_unprocessed).
function refreshHeaderBar() {
  if (currentThreadId === null) return;
  ChatBar.render(currentThreadMeta(), currentOrder);
}

function renderOrderPanel(orders, isThreadSwitch) {
  currentOrders = orders;
  el("order-body").hidden = !orders.length;
  el("order-next-step").textContent = "";
  const empty = el("order-empty");
  const select = el("order-select");
  if (!orders.length) {
    empty.style.display = "block";
    select.style.display = "none";
    el("order-detail").innerHTML = "";
    // Also clear the order-number + customer + products, else switching from a thread WITH orders
    // to one WITHOUT leaves the previous customer's order data on screen (wrong-customer risk).
    el("order-number").textContent = "";
    el("order-customer").innerHTML = "";
    el("order-products").innerHTML = "";
    if (el("order-items-edit")) el("order-items-edit").innerHTML = "";
    // Clear the action panels too (Dispatch / Mark-as-paid / Cancel): leaving a previous customer's
    // action controls on screen is a wrong-customer mutation risk (fix I).
    if (el("order-fulfil")) el("order-fulfil").innerHTML = "";
    if (el("order-paid")) el("order-paid").innerHTML = "";
    if (el("order-cancel")) el("order-cancel").innerHTML = "";
    if (el("order-tags")) el("order-tags").innerHTML = "";
    el("order-exchange").innerHTML = "";
    el("order-exchange").style.display = "none";
    if (el("order-exchange-start")) {
      el("order-exchange-start").innerHTML = "";
      el("order-exchange-start").style.display = "none";
    }
    if (el("order-return")) {
      el("order-return").innerHTML = "";
      el("order-return").style.display = "none";
    }
    currentOrder = null;
    ChatBar.render(currentThreadMeta(), null);
    return;
  }
  empty.style.display = "none";
  select.style.display = orders.length > 1 ? "block" : "none";
  select.innerHTML = "";
  orders.forEach((o, i) => {
    const opt = document.createElement("option");
    opt.value = String(i);
    opt.textContent = o.order_name;
    select.appendChild(opt);
  });
  select.onchange = () => renderOrderDetail(currentOrders[Number(select.value)]);
  // Back to the Customer tab only when a different thread is opened; reloads of the same thread
  // (order action, send, poll) must not bounce the operator out of the tab they are working in.
  if (isThreadSwitch) OrderTabs.select("customer");
  renderOrderDetail(orders[0]);
}

async function loadThread(threadId, phone, silent = false) {
  // Capture the OLD thread id BEFORE reassigning, so a genuine thread switch (not the 3s silent
  // poll refresh of the SAME thread) clears any in-progress draft + stale status. Without this a
  // draft typed for customer A survives into customer B's thread and a single Enter could misfire.
  const isThreadSwitch = threadId !== currentThreadId;
  currentThreadId = threadId;
  currentPhone = phone;
  if (isThreadSwitch) {
    el("reply-input").value = "";
    autoGrowReplyInput();
    el("reply-status").textContent = "";
  }
  markActiveThreadRow(threadId);
  const threadMeta = allThreads.find((t) => t.thread_id === threadId);
  if (isThreadSwitch) {
    // Instant header for the new thread; same-thread reloads leave the bar alone until
    // renderOrderDetail re-draws it (no blanking, no lost focus on the primary button).
    currentOrder = null;
    ChatBar.render(threadMeta || { phone: phone }, null);
  }
  try {
    const data = await api("/admin/conversations/" + encodeURIComponent(threadId));
    const container = el("chat-messages");
    container.innerHTML = "";
    if (!data.entries.length) {
      container.innerHTML = '<div id="chat-empty">No messages yet</div>';
    } else {
      let lastRenderedDate = "";
      for (const entry of data.entries) {
        const entryDate = formatBubbleDate(entry.timestamp);
        if (entryDate && entryDate !== lastRenderedDate) {
          container.appendChild(renderDateDivider(entryDate));
          lastRenderedDate = entryDate;
        }
        container.appendChild(renderBubble(entry));
      }
      container.scrollTop = container.scrollHeight;
    }
    returnButtonEnabled = data.return_button_enabled === true;
    renderOrderPanel(data.orders, isThreadSwitch);
    const resumeBtn = el("resume-ai-btn");
    const noMoreAiBtn = el("no-more-ai-btn");
    const noAiIndicator = el("no-ai-indicator");
    const isPaused = (data.paused_until && new Date(data.paused_until) > new Date()) || data.case_open;
    const isMuted = !!data.ai_muted;
    // "No more AI" mute (owner decision 2026-12-13). Resume AI clears BOTH the pause and the mute,
    // so it is shown whenever either is active. "No more AI" offers muting only when not already
    // muted; the "No AI" header indicator shows while the chat is muted.
    resumeBtn.style.display = (isPaused || isMuted) ? "inline-block" : "none";
    noMoreAiBtn.style.display = isMuted ? "none" : "inline-block";
    noAiIndicator.style.display = isMuted ? "inline-block" : "none";
    ChatBar.syncMore();
    const lastCustomerAt = lastCustomerMessageAt(data.entries);
    const withinWindow = lastCustomerAt && (Date.now() - lastCustomerAt.getTime()) < REPLY_WINDOW_MS;
    // Remember the window state so the send handler's finally re-enables the button only when a
    // reply is still allowed, instead of unconditionally (which left an enabled Send button on a
    // thread that had since scrolled outside the 24h window).
    replyWithinWindow = Boolean(withinWindow);
    const replyInput = el("reply-input");
    const replySendBtn = el("reply-send-btn");
    replyInput.disabled = !withinWindow;
    replySendBtn.disabled = !withinWindow;
    replyInput.placeholder = withinWindow
      ? "Type a message"
      : "Outside the 24-hour reply window — send a template instead";
    threadSnapshotKey = threadEntriesKey(data.entries);
    if (!silent) el("thread-status").textContent = "";
  } catch (e) {
    // A poll-triggered load (silent) must never write thread-status, which is reserved for
    // explicit user-triggered load errors.
    if (!silent) el("thread-status").textContent = e.message;
  }
}

const FILTERS = [
  { id: "all", label: "All", predicate: () => true },
  { id: "unread", label: "Unread", predicate: (t) => (t.unread_count || 0) > 0 },
  // A muted chat ("No more AI") still appears under Human -- a human is handling it -- AND under
  // its own "No AI" chip (owner decision 2026-12-13).
  { id: "handoff", label: "Human", predicate: (t) => !!t.ai_paused || !!t.case_open || !!t.ai_muted },
  { id: "muted", label: "No AI", predicate: (t) => !!t.ai_muted },
  { id: "exchange_unprocessed", label: "Unexchanged", predicate: (t) => !!t.exchange_unprocessed },
  { id: "exchange_processed", label: "Exchanged", predicate: (t) => !!t.exchange_processed },
];
let activeFilterId = "all";
// Template dropdown selection ("" = All templates). Kept as module state so it survives the
// renderFilterChips() rebuild on every poll/page render (the dropdown's DOM is recreated each time,
// like the chips, but its value is restored from here).
let templateFilterValue = "";

// Readable labels for the v2 templates (app/channels/v2_templates.py); Meta's approved copy isn't
// exposed to this page. Only v2 templates are listed here and offered in the dropdown (owner
// decision 2026-12-22): v1 names still appear in older threads' templates_sent but are filtered out
// (see isV2TemplateName) so each readable label shows once, not duplicated by a v1 + v2 pair. Any
// future v2 template falls back to underscores -> spaces, first letter capitalized, until labelled.
// Kept in sync by test_template_filter_js.py, which fails if any V2_* constant has no label here.
const TEMPLATE_LABELS = {
  v2_address: "Address confirmation",
  v2_pincode_warning: "Pincode warning",
  v2_prepaid: "Prepaid order",
  v2_cod: "COD confirmation",
  v2_dispatched: "Dispatched",
  v2_out_for_delivery: "Out for delivery",
  v2_delivered: "Delivered",
  v2_delayed: "Delayed in transit",
  v2_in_city: "In your city",
  v2_rto: "Returned (RTO)",
};

function templateLabel(name) {
  if (TEMPLATE_LABELS[name]) return TEMPLATE_LABELS[name];
  const spaced = String(name).replace(/_/g, " ");
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

// The single allowlist for the Template dropdown: a v2 template name carries the `v2_` prefix (the
// V2_* constants in app/channels/v2_templates.py). Using the prefix means a future v2 template shows
// automatically, and v1 names (cod_confirmation, order_shipped, ...) are excluded without a list.
function isV2TemplateName(name) {
  return typeof name === "string" && name.startsWith("v2_");
}

function distinctTemplateNames(threads) {
  const names = new Set();
  for (const t of threads) {
    for (const name of (t.templates_sent || [])) {
      if (isV2TemplateName(name)) names.add(name);
    }
  }
  return [...names].sort();
}

function renderTemplateFilter(container) {
  // Appended after the chips so it wraps onto its own line with them at the narrow (~400px) pane
  // width. Like the chips, this filter is purely client-side: it narrows the LOADED threads (see
  // applyThreadFilters), it does not re-query the server. Options are the distinct template names
  // seen across all loaded threads PLUS the current selection even when no loaded thread carries it
  // right now (a poll refreshing only newer rows must never drop the chosen option and silently
  // widen the view back to "All templates"); selection is restored from templateFilterValue.
  // A selection persisted from the old v1 dropdown (or any non-v2 name) snaps back to "All
  // templates" rather than lingering as a dead option that would hide every thread.
  if (templateFilterValue && !isV2TemplateName(templateFilterValue)) templateFilterValue = "";
  const names = distinctTemplateNames(allThreads);
  if (templateFilterValue && !names.includes(templateFilterValue)) names.push(templateFilterValue);
  const select = document.createElement("select");
  select.id = "template-filter";
  select.className = "template-filter";
  const allOpt = document.createElement("option");
  allOpt.value = "";
  allOpt.textContent = "All templates";
  select.appendChild(allOpt);
  for (const name of names) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = templateLabel(name);
    select.appendChild(opt);
  }
  select.value = templateFilterValue;
  select.addEventListener("change", () => {
    templateFilterValue = select.value;
    renderThreadRows(applyThreadFilters(allThreads));
  });
  container.appendChild(select);
}

function renderFilterChips() {
  const container = el("thread-filters");
  container.innerHTML = "";
  for (const f of FILTERS) {
    const btn = document.createElement("button");
    btn.className = "filter-chip" + (f.id === activeFilterId ? " active" : "");
    // Count how many CURRENTLY LOADED threads match this chip (recomputed on every render, since
    // allThreads grows as pages/polls arrive). "All" never shows a count; a 0 count shows the plain
    // label with no number (matching WhatsApp's own filter chips).
    const count = f.id === "all" ? 0 : allThreads.filter(f.predicate).length;
    btn.textContent = count > 0 ? f.label + " " + count : f.label;
    btn.addEventListener("click", () => {
      activeFilterId = f.id;
      renderFilterChips();
      renderThreadRows(applyThreadFilters(allThreads));
    });
    container.appendChild(btn);
  }
  renderTemplateFilter(container);
}

function applyThreadFilters(threads) {
  // Search is now server-side (the `q` query param), so a match over the loaded page can no longer
  // hide older chats -- only the client-only chips (Unread / Handed to human) and the Template
  // dropdown filter here. The template filter combines with the active chip (both must match).
  const chip = FILTERS.find((f) => f.id === activeFilterId) || FILTERS[0];
  return threads.filter(
    (t) =>
      chip.predicate(t) &&
      (templateFilterValue === "" || (t.templates_sent || []).includes(templateFilterValue))
  );
}

// The full set of threads currently loaded into the pane: the first page plus every "Load older"
// page appended so far. Deduped by thread_id and kept sorted newest-first by mergeThreads().
let allThreads = [];
// Keyset paging state from the most recent list fetch: the cursor for the NEXT older page and
// whether one exists. currentQuery is the active server-side search term ("" = browsing).
let nextCursor = null;
let hasMore = false;
let currentQuery = "";
let loadingOlder = false;
// Generation token to guard against race conditions: when search changes while auto-load is running,
// the new loadThreadList() call increments this, and in-flight requests from the old call detect
// they've been superseded and discard their responses to prevent corrupting the new query's state.
let loadGeneration = 0;

function conversationsUrl(params) {
  const usp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== null && v !== undefined && v !== "") usp.set(k, v);
  }
  const qs = usp.toString();
  return "/admin/conversations" + (qs ? "?" + qs : "");
}

function mergeThreads(existing, incoming) {
  // incoming wins on a thread_id collision (it carries the fresher unread/last_active state), so a
  // poll refreshing the first page updates those rows without dropping already-loaded older pages.
  const byId = new Map();
  for (const t of existing) byId.set(t.thread_id, t);
  for (const t of incoming) byId.set(t.thread_id, t);
  return [...byId.values()].sort((a, b) =>
    String(b.last_active_at || "").localeCompare(String(a.last_active_at || ""))
  );
}

function updateLoadOlderButton() {
  const btn = el("load-older-btn");
  if (!btn) return;
  btn.style.display = hasMore ? "block" : "none";
  btn.disabled = loadingOlder;
  btn.textContent = loadingOlder ? "Loading…" : "Load older chats";
}

function threadRowLabel(t) {
  const name = t.customer_name || t.phone;
  return t.unread_count > 0 ? name + ", " + t.unread_count + " unread" : name;
}

function markActiveThreadRow(threadId) {
  document.querySelectorAll(".thread-row").forEach((row) => {
    const isActive = row.dataset.threadId === String(threadId);
    row.classList.toggle("active", isActive);
    if (isActive) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
  });
}

// Lanes the operator collapsed; survives the full re-render done on every poll/page/filter change.
const collapsedLanes = new Set();

function visibleThreadRows() {
  return [...el("thread-list").querySelectorAll(".lane:not(.collapsed) .thread-row")];
}

// Enter/Space run the same activation as a click; arrows/Home/End move focus between the visible rows
// in visual order across lanes (no wrap; rows of a collapsed lane are skipped).
function onThreadRowKeydown(e, row, activate) {
  if (e.ctrlKey || e.altKey || e.metaKey) return;
  let target = null;
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault(); // Space would otherwise scroll the list
    activate();
    return;
  }
  const rows = visibleThreadRows();
  const i = rows.indexOf(row);
  if (e.key === "ArrowDown") target = rows[i + 1] || null;
  else if (e.key === "ArrowUp") target = rows[i - 1] || null;
  else if (e.key === "Home") target = rows[0] || null;
  else if (e.key === "End") target = rows[rows.length - 1] || null;
  else return;
  e.preventDefault();
  if (target) target.focus();
}

function buildThreadRow(t) {
  const row = document.createElement("div");
  row.className = "thread-row";
  row.dataset.threadId = String(t.thread_id);
  row.setAttribute("tabindex", "0");
  row.setAttribute("role", "button");
  row.setAttribute("aria-label", threadRowLabel(t));
  if (t.thread_id === currentThreadId) {
    row.classList.add("active");
    row.setAttribute("aria-current", "true");
  }
  const ts = document.createElement("span");
  ts.className = "ts";
  ts.textContent = t.last_active_at ? t.last_active_at.slice(0, 10) : "";
  const phone = document.createElement("div");
  phone.className = "phone";
  phone.textContent = t.customer_name || t.phone;
  if (t.unread_count > 0) {
    const badge = document.createElement("span");
    badge.className = "unread-badge";
    badge.textContent = String(t.unread_count);
    phone.appendChild(badge);
  }
  phone.appendChild(ts);
  const preview = document.createElement("div");
  preview.className = "preview";
  preview.textContent = t.preview || "";
  const reason = document.createElement("div");
  reason.className = "reason";
  reason.textContent = ChatState.reasonOf(t);
  const orderName = (t.order_names || [])[0];
  if (orderName) {
    const ord = document.createElement("span");
    ord.className = "reason-order";
    ord.textContent = " " + orderName; // leading space keeps screen readers from fusing the words
    reason.appendChild(ord);
  }
  row.appendChild(phone);
  row.appendChild(preview);
  row.appendChild(reason);
  const open = () => loadThread(t.thread_id, t.phone);
  row.addEventListener("click", open);
  row.addEventListener("keydown", (e) => onThreadRowKeydown(e, row, open));
  return row;
}

function renderThreadRows(threads, keepScroll = false) {
  const list = el("thread-list");
  // keepScroll is passed by in-place refreshes (poll, Refresh, "Load older"); filter/search changes
  // omit it so they still start at the top.
  const savedScroll = list.scrollTop;
  // A re-render replaces every row, which would drop keyboard focus: remember which thread's row
  // had it (only if focus was inside the list) and hand it back to the matching new row.
  const focusedRow = list.contains(document.activeElement) ? document.activeElement : null;
  const focusedThreadId = focusedRow ? focusedRow.dataset.threadId : null;
  let rowToFocus = null;
  list.innerHTML = "";
  for (const group of ChatState.groupByLane(threads)) {
    const lane = document.createElement("section");
    lane.className = "lane lane-" + group.id + (collapsedLanes.has(group.id) ? " collapsed" : "");
    lane.dataset.lane = group.id;
    const title = document.createElement("h2");
    title.className = "lane-title";
    const head = document.createElement("button");
    head.className = "lane-head";
    head.type = "button";
    head.setAttribute("aria-expanded", collapsedLanes.has(group.id) ? "false" : "true");
    head.setAttribute("aria-controls", "lane-rows-" + group.id);
    const laneName = document.createElement("span");
    laneName.className = "lane-name";
    laneName.textContent = group.label;
    const laneCount = document.createElement("span");
    laneCount.className = "lane-count";
    laneCount.textContent = String(group.threads.length);
    head.appendChild(laneName);
    head.appendChild(laneCount);
    head.addEventListener("click", () => {
      const nowCollapsed = !lane.classList.contains("collapsed");
      lane.classList.toggle("collapsed", nowCollapsed);
      if (nowCollapsed) collapsedLanes.add(group.id);
      else collapsedLanes.delete(group.id);
      head.setAttribute("aria-expanded", nowCollapsed ? "false" : "true");
    });
    title.appendChild(head);
    lane.appendChild(title);
    const rowsBox = document.createElement("div");
    rowsBox.className = "lane-rows";
    rowsBox.id = "lane-rows-" + group.id;
    for (const t of group.threads) {
      const row = buildThreadRow(t);
      rowsBox.appendChild(row);
      if (focusedThreadId !== null && row.dataset.threadId === focusedThreadId) rowToFocus = row;
    }
    lane.appendChild(rowsBox);
    list.appendChild(lane);
  }
  if (keepScroll) list.scrollTop = savedScroll;
  if (rowToFocus) rowToFocus.focus({ preventScroll: true });
}

async function loadThreadList() {
  const myGen = ++loadGeneration;
  // Claim the "loading older" UI slot for this generation immediately, releasing any state a
  // superseded generation left behind (e.g. it was mid-auto-load and its finally deferred cleanup
  // to us, or its own first-page fetch is about to fail before ever reaching autoLoadRemainingThreads).
  loadingOlder = false;
  updateLoadOlderButton();
  // A fresh load of the FIRST page (initial load or a search-term change -- NOT the Refresh button,
  // which calls refreshFirstPage() instead). Resets the paging state -- any previously appended
  // older pages are discarded and re-fetched on demand.
  try {
    const body = await api(conversationsUrl({ q: currentQuery }));
    if (myGen !== loadGeneration) return; // superseded by a newer call while this awaited
    allThreads = body.threads;
    nextCursor = body.next_cursor;
    hasMore = body.has_more;
    renderThreadRows(applyThreadFilters(allThreads));
    renderFilterChips();
    updateLoadOlderButton();
    listSnapshotKey = threadListKey(body.threads);
    el("list-status").textContent = "";
  } catch (e) {
    if (myGen !== loadGeneration) return; // a newer call owns the UI now
    el("list-status").textContent = e.message;
    return;
  }
  await autoLoadRemainingThreads(myGen);
}

// Auto-load cap for the loop below: 10 total pages (the first page fetched by loadThreadList
// above counts as page 1) at limit=50/page = up to ~500 threads loaded with no operator click.
// Bounded so a store that grows well past this still falls back to the existing manual
// "Load older chats" button instead of an unbounded burst against the shared DB pool.
const AUTO_LOAD_MAX_PAGES = 10;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function autoLoadRemainingThreads(myGen) {
  // Called right after loadThreadList's first page. Keeps fetching subsequent pages (reusing
  // fetchNextPage, the same fetch loadOlderThreads uses) until history is exhausted or
  // AUTO_LOAD_MAX_PAGES is reached, so the filter chips above (which only match allThreads) see
  // the full loaded set with no click for realistic chat volumes. loadingOlder/updateLoadOlderButton
  // are reused so the manual button stays hidden/disabled for the loop's duration.
  // myGen guards against race conditions: if search changes while auto-load runs, the new call
  // increments loadGeneration, and this call detects it via myGen !== loadGeneration and stops.
  if (!hasMore) return;
  loadingOlder = true;
  updateLoadOlderButton();
  el("list-status").textContent = "Loading chats…";
  try {
    let pagesFetched = 1;
    // Each page here costs the server a per-thread lookup, not just one query, so this loop
    // deliberately paces itself and yields on a backgrounded tab instead of firing a tight burst --
    // it shares the max_size=5 DB pool with the live webhook ack path (<5s), the same resource the
    // manual "Load older" button's own small per-click cap protects (see loadOlderThreads below).
    while (hasMore && pagesFetched < AUTO_LOAD_MAX_PAGES && nextCursor !== null) {
      if (document.hidden) break; // an unwatched background tab isn't worth the pool cost
      await fetchNextPage(myGen);
      if (myGen !== loadGeneration) return; // a newer loadThreadList call superseded this run;
                                             // stop writing/rendering on its behalf
      pagesFetched++;
      const list = el("thread-list");
      const savedScroll = list.scrollTop;
      renderThreadRows(applyThreadFilters(allThreads));
      renderFilterChips();
      list.scrollTop = savedScroll; // re-rendering clears+rebuilds the list, which would otherwise
                                     // yank an operator who started scrolling back to the top
      if (hasMore && pagesFetched < AUTO_LOAD_MAX_PAGES) await sleep(150); // pace requests instead
                                                                            // of a tight burst
    }
    el("list-status").textContent = "";
  } catch (e) {
    if (myGen !== loadGeneration) return; // a newer call owns the UI now
    el("list-status").textContent = e.message;
  } finally {
    // Only clean up if we're still the current generation. If superseded, the newer call owns
    // the UI state and will set loadingOlder/button to its own values.
    if (myGen === loadGeneration) {
      loadingOlder = false;
      updateLoadOlderButton();
    }
  }
}

async function fetchNextPage(myGen) {
  // Fetches ONE older page using the current cursor, merges it into allThreads, and updates the
  // paging state (nextCursor/hasMore). Returns true if any new thread was actually added. Shared
  // by loadOlderThreads (manual "Load older" button, calls with no generation token -- the manual
  // button's own supersession race is a separate, pre-existing, out-of-scope concern) and
  // autoLoadRemainingThreads (passes its generation token). The staleness check must happen HERE,
  // before the mutation lines, not in the caller after this function returns -- nothing runs
  // between this function's own await resolving and its state writes for a caller-side check
  // placed after the call to intercept.
  const body = await api(
    conversationsUrl({ q: currentQuery, before_last_active_at: nextCursor })
  );
  if (myGen !== undefined && myGen !== loadGeneration) return false;
  const before = allThreads.length;
  allThreads = mergeThreads(allThreads, body.threads);
  const addedNew = allThreads.length > before;
  nextCursor = body.next_cursor;
  hasMore = body.has_more;
  return addedNew;
}

async function loadOlderThreads() {
  if (!hasMore || loadingOlder || nextCursor === null) return;
  loadingOlder = true;
  updateLoadOlderButton();
  try {
    // Auto-continue across zero-net-new pages. The list is a union of sources deduped per phone by
    // their MAX stamp, but the server truncates each page to `limit` on that union BEFORE the client
    // is consulted -- so a phone whose stamp straddles the cursor across sources can re-occupy a page
    // slot and crowd out a genuinely-unseen older phone, making a whole page add zero net-new threads
    // while `has_more` is still true and real older threads remain (would have permanently hidden
    // "Load older" if we stopped on the first empty-feeling page). Keep paging while the server
    // reports more: the keyset cursor STRICTLY decreases every page (every source row is `< before`,
    // so next_cursor < before), which guarantees this loop terminates. The bound is a hard backstop
    // kept SMALL (5) so one click can never fan out into a long burst of source+per-thread queries
    // against the shared max_size=5 pool the live webhook/reply path uses -- if a genuinely-crowded
    // run needs more, the operator clicks again (has_more keeps the button visible).
    let addedNew = false;
    for (let guard = 0; guard < 5 && !addedNew; guard++) {
      addedNew = await fetchNextPage();
      if (!hasMore || nextCursor === null) break;
    }
    renderThreadRows(applyThreadFilters(allThreads), true);
    renderFilterChips();
  } catch (e) {
    el("list-status").textContent = e.message;
  } finally {
    loadingOlder = false;
    updateLoadOlderButton();
  }
}

async function refreshFirstPage() {
  // Refresh the newest page WITHOUT resetting: merge the fresh first-page rows into the loaded set
  // (mergeThreads keeps every "Load older" page already appended) and leave the paging cursor
  // (nextCursor/hasMore, which belong to the DEEPEST loaded page) untouched. Used by the Refresh
  // button so a manual refresh never silently discards the operator's scroll depth.
  const body = await api(conversationsUrl({ q: currentQuery }));
  allThreads = mergeThreads(allThreads, body.threads);
  listSnapshotKey = threadListKey(body.threads);
  renderThreadRows(applyThreadFilters(allThreads), true);
  renderFilterChips();
  refreshHeaderBar();
  el("list-status").textContent = "";
}

let searchDebounce = null;
el("thread-search").addEventListener("input", () => {
  // Debounce: search is a server round trip now, so don't fire one per keystroke.
  if (searchDebounce !== null) clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => {
    currentQuery = el("thread-search").value.trim();
    loadThreadList();
  }, 250);
});

el("load-older-btn").addEventListener("click", loadOlderThreads);

el("refresh-btn").addEventListener("click", async () => {
  try {
    await refreshFirstPage();
  } catch (e) {
    el("list-status").textContent = e.message;
  }
  if (currentThreadId !== null) {
    await loadThread(currentThreadId, currentPhone);
  }
});

el("resume-ai-btn").addEventListener("click", async () => {
  if (currentThreadId === null) return;
  await api("/admin/conversations/" + encodeURIComponent(currentThreadId) + "/resume", "POST");
  await loadThread(currentThreadId, currentPhone);
});

el("no-more-ai-btn").addEventListener("click", async () => {
  if (currentThreadId === null) return;
  await api("/admin/conversations/" + encodeURIComponent(currentThreadId) + "/no-more-ai", "POST");
  await loadThread(currentThreadId, currentPhone);
});

el("reply-send-btn").addEventListener("click", async () => {
  if (currentThreadId === null) return;
  const input = el("reply-input");
  const text = input.value.trim();
  if (!text) return;
  const btn = el("reply-send-btn");
  btn.disabled = true;
  el("reply-status").textContent = "";
  try {
    await api(
      "/admin/conversations/" + encodeURIComponent(currentThreadId) + "/messages",
      "POST",
      { text }
    );
    input.value = "";
    autoGrowReplyInput();
    await loadThread(currentThreadId, currentPhone);
  } catch (e) {
    el("reply-status").textContent = e.message;
  } finally {
    // Re-enable Send only if the thread is still within the 24h reply window; a thread that scrolled
    // out of the window (loadThread would have disabled the input) must not keep an enabled button.
    btn.disabled = !replyWithinWindow;
  }
});

el("reply-input").addEventListener("input", autoGrowReplyInput);

el("reply-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    el("reply-send-btn").click();
  }
});

let listSnapshotKey = "";
let threadSnapshotKey = "";
// Cheap-poll state (2026-08-29 egress work): the last activity signature seen for the open thread,
// tagged with its thread id. The poll compares a tiny /activity signature against this and only
// pays for the full thread fetch when it differs -- see pollTick.
let threadActivitySnapshot = null;

function threadListKey(threads) {
  // templates_sent is folded in so a NEW template send to an already-loaded thread flips the key
  // and the poll re-renders -- keeping the Template dropdown's option list fresh (per the
  // error_learnings lesson: a diff key must cover every field the UI renders).
  return threads
    .map((t) => t.thread_id + ":" + (t.last_active_at || "") + ":" + t.unread_count + ":" + t.ai_paused + ":" + t.case_open + ":" + t.ai_muted + ":order_state:" + t.order_state + ":" + (t.templates_sent || []).join(","))
    .join("|");
}

function threadEntriesKey(entries) {
  if (!entries.length) return "empty";
  const last = entries[entries.length - 1];
  // Fold every entry's status into the key so a queued -> sent/failed/undeliverable transition
  // (which changes neither the count nor the last timestamp) is still detected by the poll diff.
  const statuses = entries.map((e) => e.status || "").join(",");
  // Fold delivery_status in too: it transitions null -> delivered -> read independently of
  // status (which stays "sent" for a template row), so without this the poll never detects a
  // delivery/read change and the tick marks go stale on an open thread until a manual refresh.
  const deliveryStatuses = entries.map((e) => e.delivery_status || "").join(",");
  const shapes = entries.map((e) => (e.header ? "h" : "") + (e.buttons ? e.buttons.length : 0) + "t" + (e.text ? e.text.length : 0)).join(",");
  return entries.length + ":" + (last.timestamp || "") + ":" + statuses + ":" + deliveryStatuses + ":" + shapes;
}

let pollInFlight = false;

async function pollTick() {
  // Skip while the tab is hidden -- no point hammering the shared DB pool (max_size=5) with
  // ticks for a backgrounded admin tab that nobody is watching.
  if (document.hidden) return;
  // In-flight guard: a slow tick must not overlap with the next scheduled one and double the load.
  if (pollInFlight) return;
  pollInFlight = true;
  try {
    // Refresh only the FIRST page (no cursor) with the active search term. Diff on the first page's
    // own key so an unrelated older page already appended via "Load older" is never clobbered; merge
    // the fresh first-page rows into the loaded set (mergeThreads keeps the older pages intact).
    const body = await api(conversationsUrl({ q: currentQuery }));
    const nextListKey = threadListKey(body.threads);
    if (nextListKey !== listSnapshotKey) {
      allThreads = mergeThreads(allThreads, body.threads);
      listSnapshotKey = nextListKey;
      renderThreadRows(applyThreadFilters(allThreads), true);
      renderFilterChips();
      refreshHeaderBar();
    }
    if (currentThreadId !== null) {
      // Cheap "has this thread changed" check (2026-08-29 egress work): the open thread used to be
      // re-fetched IN FULL every tick (up to ~800 rows across 5+ tables + a mark_read write) even
      // when nothing changed. Instead fetch a tiny activity signature and only pay for the full
      // fetch when it differs. The full fetch below still runs the threadEntriesKey re-render diff
      // AND the mark_read side effect, so unread-marking still fires whenever real content arrives
      // -- just not on a no-op tick. (The initial click-to-open calls loadThread directly, bypassing
      // this check on first open.)
      const activity = await api(
        "/admin/conversations/" + encodeURIComponent(currentThreadId) + "/activity"
      );
      // Fold `paused_until` AND whether it is currently in the future into the signature: the raw
      // stamp catches an explicit pause/resume, and pausedActive catches the natural expiry of a
      // pause window (paused_until passing wall-clock time does NOT change the stored value, so
      // without this the Resume-AI button could linger after the pause has actually lapsed).
      const pausedActive = activity.paused_until && new Date(activity.paused_until) > new Date();
      // Fold `ai_muted` in too (owner decision 2026-12-13): it is a persistent state flag, so an
      // admin muting/unmuting the open thread elsewhere must flip the signature and trigger a
      // refetch -- same discipline as paused_until / case_open.
      const sig =
        (activity.latest || "") + "|" + (activity.paused_until || "") + "|" + (pausedActive ? "1" : "0") + "|" + (activity.case_open ? "1" : "0") + "|" + (activity.ai_muted ? "1" : "0");
      const changed =
        threadActivitySnapshot === null ||
        threadActivitySnapshot.threadId !== currentThreadId ||
        threadActivitySnapshot.sig !== sig;
      if (changed) {
        threadActivitySnapshot = { threadId: currentThreadId, sig };
        const data = await api("/admin/conversations/" + encodeURIComponent(currentThreadId));
        const nextThreadKey = threadEntriesKey(data.entries);
        if (nextThreadKey !== threadSnapshotKey) {
          threadSnapshotKey = nextThreadKey;
          await loadThread(currentThreadId, currentPhone, true);
        }
      }
    }
  } catch (e) {
    // Silent -- a transient poll failure shouldn't overwrite list-status/thread-status, which are
    // reserved for explicit user-triggered load errors.
  } finally {
    pollInFlight = false;
  }
}

// 10s poll (2026-08-29): raised from 3s to cut the dominant source of Supabase read egress (the
// admin chat live-poll), paired with the cheap /activity pre-check above and the batched thread
// list. 10s keeps the panel feeling live while roughly cutting the tick rate to a third.
setInterval(pollTick, 10000);

renderFilterChips();
loadThreadList();

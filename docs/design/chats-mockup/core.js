const $ = (s, root = document) => root.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
let tab = 'customer';

const stageName = (t) => (t.cancelled ? "Cancelled" : STAGES[Math.min(t.stage, STAGES.length - 1)]);
const miniDots = (t) => STAGES.map((s, i) => (i ? `<u class="${i <= t.stage ? "d" : ""}"></u>` : "") + `<i class="${i < t.stage ? "d" : i === t.stage ? "n" : ""}"></i>`).join("");

/* The merged header bar the owner picked (option 3). */
function renderStrip(t, el = $("#strip"), opts = {}) {
  el.className = "strip s3" + (t.cancelled ? " cancelled" : "");
  const how = t.due ? `<b>${t.pay}</b> ₹${t.due} due` : t.cancelled ? "Nothing due" : t.pay === "COD" ? "COD, collected" : "Paid online";
  const why = t.cancelled ? "This order was cancelled. Nothing is due." : t.why;
  el.innerHTML = `
    <div class="s3row">
      <div class="who"><h1>${esc(t.name)}</h1><div class="ph num">${esc(t.phone)}</div></div>
      <span class="sep"></span>
      <div class="ordblk"><span class="oid num">${esc(t.order)}</span><span class="pay">${how}</span></div>
      <span class="amt num">₹${t.amount}</span>
      ${t.cancelled ? `<span class="cur cancelled-tag">Cancelled</span>` : `<span class="mini" role="img" aria-label="Order progress: ${stageName(t)}">${miniDots(t)}</span><span class="cur">${stageName(t)}</span>`}
      <span class="grow"></span>
      <span class="btns"><button class="ghost quiet">More</button>${t.primary && !t.cancelled ? `<button class="go primary"${opts.describedBy ? ` aria-describedby="${opts.describedBy}"` : ""}>${esc(t.primary)}</button>` : ""}</span>
    </div>
    ${why && opts.why !== false ? `<p class="why-line">${esc(why)}</p>` : ""}`;
}

/* The original tall strip, kept for the comparison page. */
function renderStripFull(t, el = $("#strip")) {
  el.className = "strip" + (t.cancelled ? " cancelled" : "");
  const ribbon = STAGES.map((s, i) => `<li class="${i < t.stage ? "done" : i === t.stage ? "now" : ""}"><span class="dot"></span>${s}</li>`).join("");
  const how = t.due ? `<b>${t.pay}</b>, ₹${t.due} due on delivery` : `${t.pay}, nothing due`;
  el.innerHTML = `
    <div class="strip-top">
      <div><div class="ord num">${esc(t.order)}</div><div class="item">${esc(t.item)}</div></div>
      <div class="money"><div class="amt num">₹${t.amount}</div><div class="how">${how}</div></div>
    </div>
    <ol class="ribbon" aria-label="Order progress">${ribbon}</ol>
    <p class="note">This order was cancelled. Nothing is due.</p>
    <div class="strip-actions">
      <span class="why">${esc(t.why)}</span>
      ${t.primary ? `<button class="ghost quiet">More actions</button><button class="primary">${esc(t.primary)}</button>` : ""}
    </div>`;
}

function msgHtml(m, id) {
  if (m.k === "day") return `<div class="day">${esc(m.t)}</div>`;
  if (m.k === "event") return `<div class="event">${esc(m.t)}</div>`;
  if (m.k === "tmpl") return `<div class="tmpl" id="${id}"><button aria-expanded="false" data-tm="${id}">
      <span class="t-title">${esc(m.title)}</span><span class="t-meta num">${esc(m.time)}${m.read ? ", read" : ""}<span class="chev" aria-hidden="true">›</span></span>
      <span class="t-sum">${esc(m.sum)}</span></button>
      <div class="t-body">${esc(m.body)}${m.btn ? `<br><span class="t-btn">${esc(m.btn)}</span>` : ""}</div></div>`;
  const out = m.k === "out";
  return `<div class="msg ${out ? "out" : ""} ${m.admin ? "admin" : ""}">${out ? `<div class="who">${esc(m.who || "Assistant")}</div>` : ""}${esc(m.t)}<div class="meta num">${esc(m.time)}</div></div>`;
}

function renderMsgs(t, box = $("#msgs")) {
  const pre = box.id || "m";
  box.innerHTML = t.msgs.map((m, i) => msgHtml(m, `${pre}-tm${i}`)).join("");
  box.scrollTop = box.scrollHeight;
}

function tabHtml(t) {
  if (tab === "customer") return `
    ${t.newAddr ? `<div class="owed"><div class="small">New address sent at 3:12 pm</div><div style="margin-top:4px">${esc(t.newAddr)}</div></div>` : ""}
    <div class="sect-title"><h3>Delivery</h3><button class="link">Edit</button></div>
    <dl><dt>Name</dt><dd>${esc(t.name)}</dd><dt>Phone</dt><dd class="num">${esc(t.phone)}</dd>
    <dt>Address</dt><dd>${t.addr.filter(Boolean).map(esc).join("<br>")}</dd></dl>
    <p class="small" style="color:var(--c-muted);font-size:12.5px;margin-top:12px">Shown from the last sync. Edit loads the live details from Shopify.</p>`;
  if (tab === "items") return `
    <div class="sect-title"><h3>Items</h3><button class="link">Edit items</button></div>
    <div class="line"><span class="n">${esc(t.item.split(",")[0])}</span><span class="num">₹${t.amount}</span><span class="v">${esc(t.item.split(",").slice(1).join(",").trim())}, quantity 1</span></div>
    <div class="gap"></div><dl><dt>Total</dt><dd class="num">₹${t.amount}</dd></dl>`;
  if (tab === "fulfilment") return `
    ${t.due ? `<div class="owed"><div class="small">Collect on delivery</div><div class="big num">₹${t.due}</div></div>` : ""}
    <div class="sect-title"><h3>Fulfilment</h3></div>
    <dl><dt>Payment</dt><dd>${t.pay}${t.due ? ", pending" : ", paid"}</dd>
    <dt>Fulfilment</dt><dd>${t.stage >= 3 ? "Dispatched" : "Not dispatched"}</dd>
    <dt>Courier</dt><dd>${t.stage >= 3 ? "Delhivery" : "None yet"}</dd><dt>Tracking</dt><dd class="num">${t.stage >= 3 ? "DL4829174" : "None yet"}</dd></dl>
    <div class="gap"></div><div style="display:flex;gap:8px"><button class="ghost">Dispatch</button><button class="ghost quiet">Mark as paid</button></div>
    <div class="gap"></div><div class="sect-title"><h3>Cancel order</h3></div><button class="ghost quiet" style="color:var(--c-danger);border-color:var(--c-danger)">Cancel this order</button>`;
  return `<div class="sect-title"><h3>Tags</h3><button class="link">Edit</button></div>
    <div class="chips"><span class="chip">pending-confirmation</span><span class="chip">cod</span></div>`;
}

const tabsHtml = () => ["customer:Customer", "items:Items", "fulfilment:Fulfilment", "tags:Tags"]
  .map((x) => { const [k, l] = x.split(":"); return `<button role="tab" data-tab="${k}" aria-selected="${k === tab}">${l}</button>`; }).join("");
const initials = (name) => name.replace(/[^A-Za-z ]/g, "").trim().split(/\s+/).slice(0, 2).map((w) => w[0].toUpperCase()).join("");

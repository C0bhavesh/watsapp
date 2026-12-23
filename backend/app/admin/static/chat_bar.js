// Draws the header bar (customer, order, amount, progress dots, More menu, one primary action).
// All wording and rules come from ChatState; this file only maps the model onto the DOM.
(function (root) {
  const byId = (id) => document.getElementById(id);
  let primary = null; // the action currently shown on the primary button

  function setText(id, text) {
    const node = byId(id);
    node.textContent = text;
    node.hidden = !text;
  }

  function renderDots(model) {
    const box = byId("bar-dots");
    box.textContent = "";
    box.hidden = model.dots.length === 0;
    if (box.hidden) return;
    box.setAttribute("aria-label", "Order progress: " + model.stageLabel);
    model.dots.forEach((d, i) => {
      if (i > 0) {
        const bar = document.createElement("u");
        if (d.state !== "todo") bar.className = "d";
        box.appendChild(bar);
      }
      const dot = document.createElement("i");
      dot.className = d.state === "done" ? "d" : d.state === "now" ? "n" : "";
      box.appendChild(dot);
    });
  }

  function render(thread, order) {
    const model = ChatState.barModel(thread || {}, order || null);
    byId("chat-header-phone").textContent = model.name;
    byId("chat-header-number").textContent = model.name === model.phone ? "" : model.phone;
    byId("bar-order").hidden = !model.hasOrder;
    byId("bar-sep").hidden = !model.hasOrder;
    byId("bar-order-name").textContent = model.orderName;
    byId("bar-pay").textContent = model.payLine;
    setText("bar-amount", model.amount);
    renderDots(model);
    setText("bar-stage", model.stageLabel);
    byId("order-next-step").textContent = model.nextStep;

    primary = model.primary;
    const btn = byId("bar-primary");
    btn.hidden = !primary;
    btn.textContent = primary ? primary.label : "";
    if (primary) btn.setAttribute("aria-describedby", "order-next-step");
    else btn.removeAttribute("aria-describedby");
  }

  function runPrimary() {
    if (!primary) return;
    if (primary.id === "track") {
      // Only ever open a plain web link from the store's tracking data.
      if (/^https?:\/\//i.test(primary.url)) window.open(primary.url, "_blank", "noopener,noreferrer");
      return;
    }
    OrderTabs.select("fulfilment");
    OrderTabs.focusFirstControl(primary.id === "exchange" ? "order-exchange" : "order-fulfil");
  }

  function setMenu(open) {
    const menu = byId("bar-more-menu");
    menu.hidden = !open;
    byId("bar-more").setAttribute("aria-expanded", open ? "true" : "false");
  }

  function closeAndRefocus() {
    byId("bar-more").focus();
    setMenu(false);
  }

  // The More button only shows once a thread is loaded and at least one menu item is available.
  function syncMore() {
    const any = ["no-more-ai-btn", "resume-ai-btn"].some((id) => {
      const b = byId(id);
      return b && b.style.display !== "none";
    });
    byId("bar-more").hidden = !any;
    if (!any) setMenu(false);
  }

  function init() {
    const wrap = byId("bar-more").parentElement;
    byId("bar-primary").addEventListener("click", runPrimary);
    byId("bar-more").addEventListener("click", () => setMenu(byId("bar-more-menu").hidden));
    byId("bar-more-menu").addEventListener("click", closeAndRefocus);
    document.addEventListener("click", (e) => {
      if (!byId("bar-more-menu").hidden && !e.target.closest(".bar-more")) setMenu(false);
    });
    wrap.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !byId("bar-more-menu").hidden) closeAndRefocus();
    });
    wrap.addEventListener("focusout", (e) => {
      if (e.relatedTarget && !wrap.contains(e.relatedTarget)) setMenu(false);
    });
  }

  root.ChatBar = { render, syncMore };
  if (typeof document !== "undefined") init();
})(typeof window !== "undefined" ? window : globalThis);

// Tab strip of the order panel (Customer / Items / Fulfilment / Tags). Panels are plain containers
// that hold the existing order sections; the order-action scripts fill them by id and never know
// about the tabs.
(function (root) {
  const IDS = ["customer", "items", "fulfilment", "tags"];

  function select(id) {
    for (const name of IDS) {
      const on = name === id;
      const btn = document.getElementById("tabbtn-" + name);
      const panel = document.getElementById("tab-" + name);
      if (btn) {
        btn.setAttribute("aria-selected", on ? "true" : "false");
        btn.tabIndex = on ? 0 : -1;
      }
      if (panel) panel.hidden = !on;
    }
  }

  function focusFirstControl(containerId) {
    const box = document.getElementById(containerId);
    const first = box && box.querySelector("button, input, select, textarea, a[href]");
    if (first) first.focus();
  }

  function onKeydown(e) {
    const i = IDS.indexOf(e.target.id.replace("tabbtn-", ""));
    if (i < 0 || e.ctrlKey || e.altKey || e.metaKey) return;
    let next = null;
    if (e.key === "ArrowRight") next = IDS[(i + 1) % IDS.length];
    else if (e.key === "ArrowLeft") next = IDS[(i + IDS.length - 1) % IDS.length];
    else if (e.key === "Home") next = IDS[0];
    else if (e.key === "End") next = IDS[IDS.length - 1];
    else return;
    e.preventDefault();
    select(next);
    document.getElementById("tabbtn-" + next).focus();
  }

  function init() {
    const strip = document.getElementById("order-tabs");
    if (!strip) return;
    strip.addEventListener("click", (e) => {
      const btn = e.target.closest("[role=tab]");
      if (btn) select(btn.id.replace("tabbtn-", ""));
    });
    strip.addEventListener("keydown", onKeydown);
    select("customer");
  }

  root.OrderTabs = { select, focusFirstControl };
  if (typeof document !== "undefined") init();
})(typeof window !== "undefined" ? window : globalThis);

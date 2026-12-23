"""Behaviour of chat_bar.js (primary action, More menu keyboard) with a tiny stub DOM under node."""
# ruff: noqa: E501

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = r"""
const fs = require("fs");
const els = {};
let focused = null;
function mk(id, parent) {
  const e = { id, hidden: false, textContent: "", attrs: {}, handlers: {}, parent: parent || null,
    children: [], style: {}, className: "",
    setAttribute(k, v) { this.attrs[k] = String(v); }, removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(t, f) { (this.handlers[t] = this.handlers[t] || []).push(f); },
    appendChild(c) { this.children.push(c); },
    contains(n) { for (let x = n; x; x = x.parent) if (x === this) return true; return false; },
    closest() { return null; },
    get parentElement() { return this.parent; },
    focus() { focused = this; },
    fire(t, ev) { (this.handlers[t] || []).forEach((f) => f(ev)); } };
  els[id] = e;
  return e;
}
const wrap = mk("wrap");
for (const id of ["chat-header-phone", "chat-header-number", "bar-order", "bar-sep", "bar-order-name",
  "bar-pay", "bar-amount", "bar-dots", "bar-stage", "order-next-step", "bar-primary"]) mk(id);
mk("bar-more", wrap); mk("bar-more-menu", wrap).hidden = true;
const opened = [], tabs = [], focusedIds = [];
globalThis.document = { getElementById: (id) => els[id], createElement: () => mk("x" + Math.random()),
  handlers: {}, addEventListener(t, f) { (this.handlers[t] = this.handlers[t] || []).push(f); } };
globalThis.window = globalThis;
globalThis.window.open = (...a) => opened.push(a);
globalThis.OrderTabs = { select: (t) => tabs.push(t), focusFirstControl: (id) => focusedIds.push(id) };
let model = {};
globalThis.ChatState = { barModel: () => model };
eval(fs.readFileSync(process.argv[1], "utf8"));
const base = { name: "A", phone: "1", hasOrder: true, orderName: "#1", payLine: "", amount: "", stageLabel: "",
  dots: [], nextStep: "" };
const out = {};
function press(primary) {
  model = { ...base, primary };
  ChatBar.render({}, {});
  els["bar-primary"].fire("click", {});
}
press({ id: "track", label: "Track parcel", url: "javascript:alert(1)" });
out.badOpened = opened.length;
press({ id: "track", label: "Track parcel", url: "https://t.example/x" });
out.goodOpened = opened.length ? opened[0] : null;
press({ id: "exchange", label: "Process exchange" });
out.tabs = tabs; out.focusedIds = focusedIds;
const outside = mk("outside");
const menu = els["bar-more-menu"];
const openMenu = () => els["bar-more"].fire("click", {});
openMenu();
out.menuOpen = !menu.hidden;
out.expandedOpen = els["bar-more"].attrs["aria-expanded"];
focused = null;
wrap.fire("keydown", { key: "Escape" });
out.menuClosedByEsc = menu.hidden;
out.focusOnMore = focused === els["bar-more"];
out.expandedClosed = els["bar-more"].attrs["aria-expanded"];
openMenu(); focused = null;
menu.fire("click", {});
out.closedAfterItem = menu.hidden;
out.focusAfterItem = focused === els["bar-more"];
openMenu(); wrap.fire("focusout", { relatedTarget: outside });
out.closedByFocusOut = menu.hidden;
openMenu(); wrap.fire("focusout", { relatedTarget: null });
out.openOnNullFocusOut = !menu.hidden;
wrap.fire("focusout", { relatedTarget: els["bar-more-menu"] });
out.openOnInsideFocusOut = !menu.hidden;
document.handlers.click.forEach((f) => f({ target: { closest: () => ({}) } }));
out.openOnInsideClick = !menu.hidden;
document.handlers.click.forEach((f) => f({ target: { closest: () => null } }));
out.closedByOutsideClick = menu.hidden;
model = { ...base, hasOrder: false, primary: null };
ChatBar.render({}, null);
out.sepHidden = els["bar-sep"].hidden;
const noMore = mk("no-more-ai-btn"), resume = mk("resume-ai-btn");
noMore.style.display = "none"; resume.style.display = "none";
ChatBar.syncMore();
out.moreHiddenNoItems = els["bar-more"].hidden;
resume.style.display = "inline-block";
ChatBar.syncMore();
out.moreShownWithItem = !els["bar-more"].hidden;
console.log(JSON.stringify(out));
"""


@needs_node
def test_chat_bar_behaviour() -> None:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(STATIC / "chat_bar.js")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["badOpened"] == 0
    assert out["goodOpened"] == ["https://t.example/x", "_blank", "noopener,noreferrer"]
    assert out["tabs"] == ["fulfilment"] and out["focusedIds"] == ["order-exchange"]
    assert out["menuOpen"] and out["expandedOpen"] == "true"
    assert out["menuClosedByEsc"] and out["focusOnMore"] and out["expandedClosed"] == "false"
    assert out["closedAfterItem"] and out["focusAfterItem"]
    assert out["closedByFocusOut"]
    assert out["openOnNullFocusOut"] and out["openOnInsideFocusOut"] and out["openOnInsideClick"]
    assert out["closedByOutsideClick"]
    assert out["sepHidden"] is True
    assert out["moreHiddenNoItems"] is True and out["moreShownWithItem"] is True

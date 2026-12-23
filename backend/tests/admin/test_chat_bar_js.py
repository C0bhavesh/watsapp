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
  addEventListener() {} };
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
els["bar-more"].fire("click", {});
out.menuOpen = !els["bar-more-menu"].hidden;
els["bar-more"].focus();
wrap.fire("keydown", { key: "Escape" });
out.menuClosedByEsc = els["bar-more-menu"].hidden;
out.focusOnMore = focused === els["bar-more"];
els["bar-more"].fire("click", {});
els["bar-more-menu"].fire("click", {});
out.closedAfterItem = els["bar-more-menu"].hidden;
out.focusAfterItem = focused === els["bar-more"];
model = { ...base, hasOrder: false, primary: null };
ChatBar.render({}, null);
out.sepHidden = els["bar-sep"].hidden;
console.log(JSON.stringify(out));
"""


@needs_node
def test_chat_bar_behaviour() -> None:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(STATIC / "chat_bar.js")],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["badOpened"] == 0
    assert out["goodOpened"] == ["https://t.example/x", "_blank", "noopener,noreferrer"]
    assert out["tabs"] == ["fulfilment"] and out["focusedIds"] == ["order-exchange"]
    assert out["menuOpen"] and out["menuClosedByEsc"] and out["focusOnMore"]
    assert out["closedAfterItem"] and out["focusAfterItem"]
    assert out["sepHidden"] is True

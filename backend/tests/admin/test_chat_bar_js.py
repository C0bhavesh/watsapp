"""Behaviour of chat_bar.js (bar content, AI buttons) with a tiny stub DOM under node."""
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
for (const id of ["chat-header-phone", "chat-header-number", "bar-order", "bar-sep", "bar-order-name",
  "bar-pay", "bar-amount", "bar-dots", "bar-stage", "order-next-step", "bar-ai", "no-more-ai-btn",
  "resume-ai-btn"]) mk(id);
els["bar-ai"].hidden = true;
globalThis.document = { getElementById: (id) => els[id], createElement: () => mk("x" + Math.random()),
  handlers: {}, addEventListener(t, f) { (this.handlers[t] = this.handlers[t] || []).push(f); } };
globalThis.window = globalThis;
let model = {};
globalThis.ChatState = { barModel: () => model, aiControlsOf: (t) => ({ muted: !!t.m, canMute: !t.m, canResume: !!(t.m || t.r) }) };
eval(fs.readFileSync(process.argv[1], "utf8"));
const base = { name: "A", phone: "1", hasOrder: true, orderName: "#1", payLine: "", amount: "", stageLabel: "",
  dots: [], nextStep: "" };
const out = {};
const snap = () => ({ hidden: els["bar-ai"].hidden, pressed: els["no-more-ai-btn"].attrs["aria-pressed"],
  muteDisabled: els["no-more-ai-btn"].attrs["aria-disabled"], resumeDisabled: els["resume-ai-btn"].attrs["aria-disabled"] });
model = { ...base, hasOrder: false };
ChatBar.render({}, null);  // a thread with no orders still gets the AI buttons
out.sepHidden = els["bar-sep"].hidden;
out.noOrder = snap();
model = base;
ChatBar.render({ m: true }, {});
out.muted = snap();
ChatBar.render({ r: true }, {});
out.paused = snap();
ChatBar.setAi({ muted: false, canMute: true, canResume: false });
out.reset = snap();
out.noMore = typeof ChatBar.syncMore;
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
    assert out["sepHidden"] is True
    assert out["noOrder"] == {"hidden": False, "pressed": "false", "muteDisabled": "false", "resumeDisabled": "true"}
    assert out["muted"] == {"hidden": False, "pressed": "true", "muteDisabled": "true", "resumeDisabled": "false"}
    assert out["paused"] == {"hidden": False, "pressed": "false", "muteDisabled": "false", "resumeDisabled": "false"}
    assert out["reset"]["resumeDisabled"] == "true"
    assert out["noMore"] == "undefined"  # the More menu plumbing is gone

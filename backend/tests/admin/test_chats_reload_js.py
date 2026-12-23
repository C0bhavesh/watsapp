"""Same-thread reloads keep the order tab and header bar (chats.js, under node)."""
# ruff: noqa: E501

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CHATS_JS = Path(__file__).resolve().parents[2] / "app" / "admin" / "static" / "chats.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
function slice(marker) {
  const i = src.indexOf(marker);
  if (i < 0) throw new Error("not found: " + marker);
  const open = src.indexOf("{", i);
  let depth = 0;
  for (let k = open; k < src.length; k++) {
    if (src[k] === "{") depth++;
    else if (src[k] === "}" && --depth === 0) return src.slice(i, k + 1);
  }
  throw new Error("unbalanced");
}
const pieces = [slice("function refreshHeaderBar("), slice("function renderOrderPanel(")].join("\n");
const run = new Function("document", "el", "OrderTabs", "ChatBar", "renderOrderDetail",
  "currentThreadMeta", "state",
  `let currentOrders = [], currentOrder = state.currentOrder, currentThreadId = state.threadId;
   ${pieces}
   ${process.argv[2]}`);
const node = () => ({ style: {}, innerHTML: "", textContent: "", appendChild() {}, set onchange(v) {} });
const nodes = {};
const el = (id) => (nodes[id] = nodes[id] || node());
const document = { createElement: node };
const tabs = [], bars = [];
const OrderTabs = { select: (t) => tabs.push(t) };
const ChatBar = { render: (t, o) => bars.push(o) };
const out = run(document, el, OrderTabs, ChatBar, () => {}, () => ({ phone: "1" }),
  { currentOrder: { order_name: "#9" }, threadId: "t1" });
console.log(JSON.stringify({ out, tabs, bars }));
"""

DRIVER = """
const orders = [{ order_name: "#1" }];
renderOrderPanel(orders, false);
renderOrderPanel(orders, true);
refreshHeaderBar();
currentThreadId = null;
refreshHeaderBar();
return null;
"""


@needs_node
def test_tab_resets_only_on_thread_switch_and_bar_refresh_reuses_order() -> None:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(CHATS_JS), DRIVER],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    assert res["tabs"] == ["customer"]  # only the thread-switch call selects a tab
    # refreshHeaderBar re-renders with the order already loaded, and does nothing without a thread
    assert res["bars"] == [{"order_name": "#9"}]


def test_load_thread_renders_no_order_bar_only_on_switch() -> None:
    src = CHATS_JS.read_text(encoding="utf-8")
    assert re.search(
        r"if \(isThreadSwitch\) \{[^}]*ChatBar\.render\(threadMeta \|\| \{ phone: phone \}, null\);",
        src,
        re.S,
    )

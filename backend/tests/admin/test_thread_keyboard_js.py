"""Keyboard access for the admin chats thread list (chats.js / chats.css).

Rows are built in JS, so the behaviour is exercised under node: the relevant functions are sliced
out of the real ``chats.js`` by name and run against a minimal DOM stub (same approach as
``test_template_filter_js.py``). Node-driven tests are skipped when node is not installed; the
CSS assertions run everywhere. Real browser :focus-visible rendering is NOT exercised here.
"""

# ruff: noqa: E501  (the embedded node harness has long JS lines)
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
CHATS_JS = STATIC / "chats.js"
CHATS_CSS = STATIC / "chats.css"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");

function sliceBraced(marker) {
  const i = src.indexOf(marker);
  if (i < 0) throw new Error("not found: " + marker);
  const open = src.indexOf("{", i);
  let depth = 0;
  for (let k = open; k < src.length; k++) {
    if (src[k] === "{") depth++;
    else if (src[k] === "}") { depth--; if (depth === 0) return src.slice(i, k + 1); }
  }
  throw new Error("unbalanced " + marker);
}

const ChatState = require(process.argv[2]);   // path to chat_state.js, passed by the Python runner

const pieces = [
  sliceBraced("function el("),
  sliceBraced("function threadRowLabel("),
  sliceBraced("function markActiveThreadRow("),
  sliceBraced("function visibleThreadRows("),
  sliceBraced("function onThreadRowKeydown("),
  sliceBraced("function buildThreadRow("),
  sliceBraced("function renderThreadRows("),
].join("\n");

class El {
  constructor(tag) {
    this.tag = tag; this.children = []; this.parentElement = null; this.dataset = {};
    this.attrs = {}; this.listeners = {}; this.cls = new Set(); this.className = "";
    this.classList = {
      add: (c) => this.cls.add(c),
      contains: (c) => this.cls.has(c) || this.className.split(" ").includes(c),
      toggle: (c, on) => {
        if (on) this.cls.add(c);
        else { this.cls.delete(c); this.className = this.className.split(" ").filter((x) => x !== c).join(" "); }
      },
    };
  }
  appendChild(c) { c.parentElement = this; this.children.push(c); }
  contains(n) { return this.children.some((c) => c === n || c.contains(n)); }
  set innerHTML(v) {
    const drop = (c) => {
      c.parentElement = null;
      if (doc.activeElement === c) doc.activeElement = doc.body;
      c.children.forEach(drop); // removing a lane removes its rows too
    };
    this.children.forEach(drop);
    this.children = [];
  }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get previousElementSibling() {
    const s = this.parentElement.children; return s[s.indexOf(this) - 1] || null;
  }
  get nextElementSibling() {
    const s = this.parentElement.children; return s[s.indexOf(this) + 1] || null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(t, f) { this.listeners[t] = f; }
  focus() { doc.activeElement = this; doc.focusCalls++; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n, inCollapsed) => {
      for (const c of n.children) {
        const collapsed = inCollapsed || c.classList.contains("collapsed");
        if (c.classList.contains("thread-row")) {
          if (sel === ".thread-row" || !collapsed) out.push(c);
        } else walk(c, collapsed);
      }
    };
    walk(this, false);
    return out;
  }
  get textContent() {
    return (this._t || "") + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) { this._t = v; }
}

const doc = { focusCalls: 0, body: new El("body"), activeElement: null };
doc.activeElement = doc.body;
const list = new El("div");
list.scrollTop = 0;
const origSet = Object.getOwnPropertyDescriptor(El.prototype, "innerHTML").set;
Object.defineProperty(list, "innerHTML", {
  set(v) { origSet.call(this, v); this.scrollTop = 0; }, // a real clear resets the scroll offset
});
const search = new El("input");
doc.createElement = (t) => new El(t);
doc.getElementById = (id) => (id === "thread-list" ? list : null);
doc.querySelectorAll = () => list.querySelectorAll(".thread-row");

const loads = [];
const makeKey = (key, extra) => ({
  key, ctrlKey: false, altKey: false, metaKey: false, prevented: false,
  preventDefault() { this.prevented = true; }, ...(extra || {}),
});

const build = new Function(
  "document", "currentThreadId", "loadThread", "ChatState",
  "const collapsedLanes = new Set();\n" + pieces + "\nreturn { renderThreadRows, onThreadRowKeydown, markActiveThreadRow, threadRowLabel };"
);

let s = "";
process.stdin.on("data", (d) => (s += d)).on("end", () => {
  const job = JSON.parse(s);
  const api = build(doc, job.currentThreadId ?? null, (id, phone) => loads.push([id, phone]), ChatState);
  const rows = () => list.querySelectorAll(".thread-row");
  const attrs = (r) => ({
    tabindex: r.getAttribute("tabindex"), role: r.getAttribute("role"),
    label: r.getAttribute("aria-label"), current: r.getAttribute("aria-current"),
  });
  let out;
  if (job.op === "render") {
    api.renderThreadRows(job.threads);
    out = rows().map(attrs);
  } else if (job.op === "key") {
    api.renderThreadRows(job.threads);
    if (job.collapse) list.children.find((l) => l.dataset.lane === job.collapse).children[0].children[0].listeners.click();
    const row = rows()[job.from];
    doc.activeElement = row;
    const ev = makeKey(job.key, job.mods);
    row.listeners.keydown(ev);
    out = {
      prevented: ev.prevented, loads,
      focusedIndex: list.querySelectorAll(".lane:not(.collapsed) .thread-row").indexOf(doc.activeElement),
    };
  } else if (job.op === "rerender") {
    api.renderThreadRows(job.threads);
    if (job.focusIndex === "search") doc.activeElement = search;
    else if (job.focusIndex !== null) rows()[job.focusIndex].focus();
    doc.focusCalls = 0;
    api.renderThreadRows(job.next);
    out = {
      focusedId: doc.activeElement && doc.activeElement.dataset
        ? doc.activeElement.dataset.threadId ?? null : null,
      activeIsSearch: doc.activeElement === search,
      activeIsBody: doc.activeElement === doc.body,
      focusCalls: doc.focusCalls,
    };
  } else if (job.op === "scroll") {
    api.renderThreadRows(job.threads);
    list.scrollTop = 240;
    api.renderThreadRows(job.next, job.keep);
    out = list.scrollTop;
  } else if (job.op === "mark") {
    api.renderThreadRows(job.threads);
    api.markActiveThreadRow(job.id);
    out = rows().map((r) => ({
      active: r.classList.contains("active"), current: r.getAttribute("aria-current"),
    }));
  } else if (job.op === "lanes") {
    api.renderThreadRows(job.threads);
    if (job.collapse) list.children.find((l) => l.dataset.lane === job.collapse).children[0].children[0].listeners.click();
    if (job.rerender) api.renderThreadRows(job.threads);
    out = list.children.map((l) => ({
      lane: l.dataset.lane,
      collapsed: l.classList.contains("collapsed"),
      expanded: l.children[0].children[0].getAttribute("aria-expanded"),
      count: l.children[0].children[0].children[1].textContent,
      rows: l.children[1].children.map((r) => ({ id: r.dataset.threadId, reason: r.children[2].textContent })),
    }));
  }
  console.log(JSON.stringify(out));
});
"""

T = [
    {
        "thread_id": "a",
        "phone": "9111",
        "customer_name": "Asha",
        "unread_count": 3,
        "preview": "hi",
        "last_active_at": "2026-12-01T00:00:00",
    },
    {
        "thread_id": "b",
        "phone": "9222",
        "customer_name": None,
        "unread_count": 0,
        "preview": "yo",
        "last_active_at": "2026-12-02T00:00:00",
    },
    {
        "thread_id": "c",
        "phone": "9333",
        "customer_name": "Cy",
        "unread_count": 0,
        "preview": "",
        "last_active_at": None,
    },
]


def _run(job: dict[str, object]) -> object:
    proc = subprocess.run(
        [NODE, "-e", _HARNESS, str(CHATS_JS), str(STATIC / "chat_state.js")],
        input=json.dumps(job),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_node
def test_rows_are_focusable_buttons_with_accessible_name() -> None:
    out = _run({"op": "render", "threads": T})
    assert all(r["tabindex"] == "0" and r["role"] == "button" for r in out)  # type: ignore[index, union-attr]
    assert out[0]["label"] == "Asha, 3 unread"  # type: ignore[index]
    assert out[1]["label"] == "9222"  # type: ignore[index]  # falls back to phone, no unread


@needs_node
def test_current_thread_row_has_aria_current_on_render() -> None:
    out = _run({"op": "render", "threads": T, "currentThreadId": "b"})
    assert [r["current"] for r in out] == [None, "true", None]  # type: ignore[index, union-attr]


@needs_node
@pytest.mark.parametrize("key", ["Enter", " "])
def test_enter_and_space_activate_like_a_click(key: str) -> None:
    out = _run({"op": "key", "threads": T, "from": 1, "key": key})
    assert out["loads"] == [["b", "9222"]]  # type: ignore[index]
    assert out["prevented"] is True  # type: ignore[index]


@needs_node
@pytest.mark.parametrize("mods", [{"ctrlKey": True}, {"altKey": True}, {"metaKey": True}])
def test_modifier_keys_are_ignored(mods: dict[str, bool]) -> None:
    out = _run({"op": "key", "threads": T, "from": 1, "key": "Enter", "mods": mods})
    assert out["loads"] == []  # type: ignore[index]
    assert out["prevented"] is False  # type: ignore[index]


@needs_node
@pytest.mark.parametrize(
    ("key", "start", "expected"),
    [
        ("ArrowDown", 0, 1),
        ("ArrowDown", 2, 2),  # no wrap
        ("ArrowUp", 2, 1),
        ("ArrowUp", 0, 0),  # no wrap
        ("Home", 2, 0),
        ("End", 0, 2),
    ],
)
def test_arrow_home_end_move_focus(key: str, start: int, expected: int) -> None:
    out = _run({"op": "key", "threads": T, "from": start, "key": key})
    assert out["focusedIndex"] == expected  # type: ignore[index]
    assert out["loads"] == []  # type: ignore[index]


@needs_node
def test_rerender_restores_focus_to_same_thread() -> None:
    out = _run({"op": "rerender", "threads": T, "focusIndex": 1, "next": [T[2], T[1], T[0]]})
    assert out["focusedId"] == "b"  # type: ignore[index]


@needs_node
def test_rerender_does_not_steal_focus_from_elsewhere() -> None:
    out = _run({"op": "rerender", "threads": T, "focusIndex": "search", "next": T})
    assert out["activeIsSearch"] is True  # type: ignore[index]
    assert out["focusCalls"] == 0  # type: ignore[index]


@needs_node
def test_rerender_does_not_focus_when_nothing_focused_or_thread_gone() -> None:
    nothing = _run({"op": "rerender", "threads": T, "focusIndex": None, "next": T})
    assert nothing["focusCalls"] == 0  # type: ignore[index]
    gone = _run({"op": "rerender", "threads": T, "focusIndex": 1, "next": [T[0], T[2]]})
    assert gone["focusCalls"] == 0  # type: ignore[index]
    assert gone["activeIsBody"] is True  # type: ignore[index]


@needs_node
def test_mark_active_toggles_class_and_aria_current() -> None:
    out = _run({"op": "mark", "threads": T, "id": "c"})
    assert out == [
        {"active": False, "current": None},
        {"active": False, "current": None},
        {"active": True, "current": "true"},
    ]


def test_load_thread_uses_the_shared_active_marker() -> None:
    src = CHATS_JS.read_text(encoding="utf-8")
    body = src[src.index("async function loadThread(") :]
    body = body[: body.index("const threadMeta")]
    assert "markActiveThreadRow(threadId)" in body
    assert 'classList.toggle("active"' not in body


def test_focus_ring_is_not_clipped_inside_scroll_container() -> None:
    css = CHATS_CSS.read_text(encoding="utf-8")
    rule = re.search(r"\.thread-row:focus-visible\s*\{([^}]*)\}", css)
    assert rule is not None, ".thread-row:focus-visible rule missing"
    assert "outline-offset: -2px" in rule.group(1)
    assert not re.search(r"\.thread-row[^{]*\{[^}]*outline:\s*none", css)


@needs_node
def test_rerender_keeps_scroll_when_asked() -> None:
    job = {"op": "scroll", "threads": T, "next": [T[1], *T], "keep": True}
    assert _run(job) == 240


@needs_node
def test_rerender_resets_scroll_by_default() -> None:
    # Filter / search changes are deliberate resets and must still start at the top.
    assert _run({"op": "scroll", "threads": T, "next": T}) == 0


def test_poll_and_load_older_refresh_keep_scroll() -> None:
    src = CHATS_JS.read_text(encoding="utf-8")
    assert src.count("renderThreadRows(applyThreadFilters(allThreads), true)") == 3


LT = [
    {"thread_id": "p", "phone": "1", "ai_paused": True, "order_names": ["tavas1"], "preview": "a"},
    {"thread_id": "q", "phone": "2", "order_state": "open", "order_names": [], "preview": "b"},
    {
        "thread_id": "r",
        "phone": "3",
        "order_state": "delivered",
        "order_names": ["tavas3"],
        "preview": "c",
    },
]


@needs_node
def test_threads_are_grouped_into_lanes_with_counts_and_reasons() -> None:
    lanes = _run({"op": "lanes", "threads": LT})
    assert [(lane["lane"], lane["count"]) for lane in lanes] == [  # type: ignore[index, union-attr]
        ("needs", "1"),
        ("bot", "1"),
        ("done", "1"),
    ]
    assert lanes[0]["rows"] == [{"id": "p", "reason": "Waiting for you tavas1"}]  # type: ignore[index]
    assert lanes[1]["rows"] == [{"id": "q", "reason": "Not dispatched"}]  # type: ignore[index]
    assert lanes[2]["rows"] == [{"id": "r", "reason": "Delivered tavas3"}]  # type: ignore[index]


@needs_node
def test_no_threads_render_no_lanes() -> None:
    assert _run({"op": "lanes", "threads": []}) == []


@needs_node
def test_arrow_keys_cross_lanes_in_visual_order() -> None:
    # needs(p) -> bot(q) -> done(r): rows() order is p, q, r
    down = _run({"op": "key", "threads": LT, "from": 0, "key": "ArrowDown"})
    assert down["focusedIndex"] == 1  # type: ignore[index]
    end = _run({"op": "key", "threads": LT, "from": 0, "key": "End"})
    assert end["focusedIndex"] == 2  # type: ignore[index]
    home = _run({"op": "key", "threads": LT, "from": 2, "key": "Home"})
    assert home["focusedIndex"] == 0  # type: ignore[index]


@needs_node
def test_collapsed_lane_survives_rerender_and_is_skipped_by_arrows() -> None:
    lanes = _run({"op": "lanes", "threads": LT, "collapse": "bot", "rerender": True})
    bot = next(lane for lane in lanes if lane["lane"] == "bot")  # type: ignore[index, union-attr]
    assert bot["collapsed"] is True and bot["expanded"] == "false"
    # q is collapsed away, so ArrowDown from p lands on r (index 1 of the visible rows)
    down = _run({"op": "key", "threads": LT, "from": 0, "key": "ArrowDown", "collapse": "bot"})
    assert down["focusedIndex"] == 1  # type: ignore[index]

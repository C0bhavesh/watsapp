"""Behavioural coverage for the admin chats Template filter (chats.js).

Three guarantees:
- every ``V2_*`` template constant the bot can send (parsed live from ``v2_templates.py`` so the
  check cannot drift) has a readable label in ``TEMPLATE_LABELS``;
- ``applyThreadFilters`` ANDs the active chip predicate with the template selection, rather than
  letting one replace the other;
- a selected template stays available in the dropdown even when no currently-loaded thread carries
  it, so a poll can never silently widen the filter back to "All templates".

The JS tests drive the real ``chats.js`` source via node: the relevant functions are sliced out by
name and run inside a ``new Function`` sandbox, so the assertions track the shipped code.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import app.channels.v2_templates as v2_templates

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
CHATS_JS = STATIC / "chats.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")


def _v2_template_names() -> list[str]:
    # Parsed from the module itself (not hard-coded here) so a new V2_* constant forces a new label.
    return sorted(
        value
        for name, value in vars(v2_templates).items()
        if name.startswith("V2_") and isinstance(value, str)
    )


def _labelled_keys() -> set[str]:
    src = CHATS_JS.read_text(encoding="utf-8")
    block = re.search(r"const TEMPLATE_LABELS = \{(.*?)\};", src, re.DOTALL)
    assert block is not None, "TEMPLATE_LABELS object not found in chats.js"
    return set(re.findall(r"(\w+):\s*\"", block.group(1)))


def test_every_v2_template_has_a_readable_label() -> None:
    labelled_keys = _labelled_keys()
    names = _v2_template_names()
    assert names, "no V2_* template constants parsed from v2_templates.py"
    missing = [n for n in names if n not in labelled_keys]
    assert not missing, f"V2 templates without a TEMPLATE_LABELS entry: {missing}"


def test_template_labels_contains_only_v2_keys() -> None:
    # The dropdown is v2-only (owner decision 2026-12-22): every old v1 label entry
    # (cod_confirmation, order_shipped, ...) must be gone so no readable label shows twice.
    labelled_keys = _labelled_keys()
    assert labelled_keys, "no label keys parsed from TEMPLATE_LABELS"
    non_v2 = sorted(k for k in labelled_keys if not k.startswith("v2_"))
    assert not non_v2, f"non-v2 template labels must be removed: {non_v2}"


# --- node-driven behavioural tests -----------------------------------------------------------

# Slices the named top-level functions/consts out of chats.js and runs them in a sandbox, so the
# browser-only module (DOM side effects at import, no CommonJS export) can still be unit-tested.
_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");

function matchBalanced(text, startIdx, open, close) {
  let depth = 0;
  for (let k = startIdx; k < text.length; k++) {
    if (text[k] === open) depth++;
    else if (text[k] === close) { depth--; if (depth === 0) return text.slice(startIdx, k + 1); }
  }
  throw new Error("unbalanced from index " + startIdx);
}

function sliceBraced(marker) {
  const i = src.indexOf(marker);
  if (i < 0) throw new Error("not found: " + marker);
  const open = src.indexOf("{", i);
  return src.slice(i, open) + matchBalanced(src, open, "{", "}");
}

function sliceBracketed(marker) {
  const i = src.indexOf(marker);
  if (i < 0) throw new Error("not found: " + marker);
  const open = src.indexOf("[", i);
  return src.slice(i, open) + matchBalanced(src, open, "[", "]");
}

const pieces = [
  sliceBraced("const TEMPLATE_LABELS = {"),
  sliceBraced("function templateLabel("),
  sliceBraced("function isV2TemplateName("),
  sliceBraced("function distinctTemplateNames("),
  sliceBracketed("const FILTERS = ["),
  sliceBraced("function applyThreadFilters("),
  sliceBraced("function renderTemplateFilter("),
].join("\n");

const driver = `
  if (op === "filter") return applyThreadFilters(allThreads);
  if (op === "render") {
    const container = { children: [], appendChild(c) { this.children.push(c); } };
    renderTemplateFilter(container);
    const select = container.children.find((c) => c.tag === "select");
    return {
      options: select.children.map((o) => ({ value: o.value, text: o.textContent })),
      selectValue: select.value,
      templateFilterValue: templateFilterValue,
    };
  }
  throw new Error("unknown op " + op);
`;

const run = new Function(
  "op", "document", "allThreads", "templateFilterValue", "activeFilterId", "renderThreadRows",
  pieces + "\n" + driver
);

const mkEl = (tag) => ({
  tag, children: [],
  appendChild(c) { this.children.push(c); },
  addEventListener() {},
  setAttribute() {},
});
const document = { createElement: mkEl };

let s = "";
process.stdin.on("data", (d) => (s += d)).on("end", () => {
  const job = JSON.parse(s);
  const out = run(
    job.op, document, job.allThreads || [], job.templateFilterValue || "",
    job.activeFilterId || "all", () => {}
  );
  console.log(JSON.stringify(out));
});
"""


def _run(job: dict[str, object]) -> object:
    proc = subprocess.run(
        [NODE, "-e", _HARNESS, str(CHATS_JS)],
        input=json.dumps(job),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_node
def test_template_filter_ands_with_active_chip() -> None:
    threads = [
        {"thread_id": 1, "unread_count": 2, "templates_sent": ["v2_cod"]},
        {"thread_id": 2, "unread_count": 0, "templates_sent": ["v2_cod"]},
        {"thread_id": 3, "unread_count": 5, "templates_sent": ["v2_prepaid"]},
    ]
    # Unread chip + v2_cod => only thread 1 (unread AND cod-sent); not 2 (read) or 3 (prepaid).
    out = _run(
        {"op": "filter", "allThreads": threads, "activeFilterId": "unread",
         "templateFilterValue": "v2_cod"}
    )
    assert [t["thread_id"] for t in out] == [1]  # type: ignore[index, union-attr]


@needs_node
def test_template_filter_empty_selection_keeps_whole_chip_result() -> None:
    threads = [
        {"thread_id": 1, "unread_count": 2, "templates_sent": ["v2_cod"]},
        {"thread_id": 2, "unread_count": 1, "templates_sent": []},
    ]
    out = _run(
        {"op": "filter", "allThreads": threads, "activeFilterId": "unread",
         "templateFilterValue": ""}
    )
    assert [t["thread_id"] for t in out] == [1, 2]  # type: ignore[index, union-attr]


@needs_node
def test_selected_template_survives_absence_from_loaded_threads() -> None:
    # The chosen template is not carried by any loaded thread (e.g. those rows scrolled off / a poll
    # refreshed only newer rows). The dropdown must still offer it and keep it selected, never
    # silently snapping back to "All templates".
    threads = [{"thread_id": 1, "templates_sent": ["v2_prepaid"]}]
    out = _run({"op": "render", "allThreads": threads, "templateFilterValue": "v2_cod"})
    values = [o["value"] for o in out["options"]]  # type: ignore[index, union-attr]
    assert "v2_cod" in values
    assert out["selectValue"] == "v2_cod"  # type: ignore[index, call-overload]
    assert out["templateFilterValue"] == "v2_cod"  # type: ignore[index, call-overload]


@needs_node
def test_distinct_template_options_still_listed_and_sorted() -> None:
    threads = [
        {"thread_id": 1, "templates_sent": ["v2_prepaid", "v2_cod"]},
        {"thread_id": 2, "templates_sent": ["v2_cod"]},
    ]
    out = _run({"op": "render", "allThreads": threads, "templateFilterValue": ""})
    values = [o["value"] for o in out["options"]]  # type: ignore[index, union-attr]
    # "" (All templates) first, then the distinct loaded names sorted.
    assert values == ["", "v2_cod", "v2_prepaid"]


@needs_node
def test_v1_template_names_excluded_from_options() -> None:
    # Older threads still carry v1 names in templates_sent, but the dropdown is v2-only now:
    # a v1 name must never appear as an option (owner decision 2026-12-22).
    threads = [
        {"thread_id": 1, "templates_sent": ["cod_confirmation", "v2_cod"]},
        {
            "thread_id": 2,
            "templates_sent": ["order_shipped", "order_confirmation_cod", "v2_prepaid"],
        },
    ]
    out = _run({"op": "render", "allThreads": threads, "templateFilterValue": ""})
    values = [o["value"] for o in out["options"]]  # type: ignore[index, union-attr]
    assert values == ["", "v2_cod", "v2_prepaid"]
    for v1 in ("cod_confirmation", "order_shipped", "order_confirmation_cod"):
        assert v1 not in values


@needs_node
def test_v2_template_options_use_readable_labels() -> None:
    # Each v2 option shows its readable label, not the underscores->spaces fallback.
    threads = [{"thread_id": 1, "templates_sent": ["v2_cod", "v2_prepaid"]}]
    out = _run({"op": "render", "allThreads": threads, "templateFilterValue": ""})
    by_value = {o["value"]: o["text"] for o in out["options"]}  # type: ignore[index, union-attr]
    assert by_value["v2_cod"] == "COD confirmation"
    assert by_value["v2_prepaid"] == "Prepaid order"


@needs_node
def test_non_v2_selection_resets_to_all_templates() -> None:
    # A selection persisted from the old v1 dropdown must snap back to "All templates" rather than
    # lingering as a dead option that would hide every thread.
    threads = [{"thread_id": 1, "templates_sent": ["v2_cod"]}]
    out = _run({"op": "render", "allThreads": threads, "templateFilterValue": "cod_confirmation"})
    values = [o["value"] for o in out["options"]]  # type: ignore[index, union-attr]
    assert "cod_confirmation" not in values
    assert out["selectValue"] == ""  # type: ignore[index, call-overload]
    assert out["templateFilterValue"] == ""  # type: ignore[index, call-overload]

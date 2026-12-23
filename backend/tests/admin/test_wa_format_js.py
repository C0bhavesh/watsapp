import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
WA_FORMAT = STATIC / "wa_format.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = """
const wf = require(process.argv[1]);
let s = ""; process.stdin.on("data", d => s += d).on("end", () => {
  const job = JSON.parse(s);
  let out;
  if (job.op === "tokenize") out = job.items.map(t => wf.tokenize(t));
  else if (job.op === "url") out = job.items.map(u => wf.isAllowedImageUrl(u));
  else {
    const mk = (tag) => ({ tag, children: [], appendChild(c) { this.children.push(c); } });
    const doc = { createElement: mk, createTextNode: (v) => ({ text: v }) };
    const root = mk("root");
    wf.renderWhatsAppText(root, job.items[0], doc);
    out = root;
  }
  console.log(JSON.stringify(out));
});
"""


def _run(op: str, items: list[object]) -> object:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(WA_FORMAT)],
        input=json.dumps({"op": op, "items": items}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=True,
    )
    return json.loads(proc.stdout)


def T(v: str) -> dict[str, object]:
    return {"t": "text", "v": v}


@needs_node
def test_tokenizer_basic_formats() -> None:
    out = _run("tokenize", ["*b*", "_i_", "~s~", "`c`", "a *b* c"])
    assert out[0] == [{"t": "strong", "c": [T("b")]}]  # type: ignore[index]
    assert out[1] == [{"t": "em", "c": [T("i")]}]  # type: ignore[index]
    assert out[2] == [{"t": "s", "c": [T("s")]}]  # type: ignore[index]
    assert out[3] == [{"t": "code", "c": [T("c")]}]  # type: ignore[index]
    assert out[4] == [T("a "), {"t": "strong", "c": [T("b")]}, T(" c")]  # type: ignore[index]


@needs_node
def test_tokenizer_nesting_unmatched_and_word_boundaries() -> None:
    out = _run("tokenize", ["*_x_*", "*unclosed", "a*b*c", "snake_case_name", "* spaced *", "**"])
    assert out[0] == [{"t": "strong", "c": [{"t": "em", "c": [T("x")]}]}]  # type: ignore[index]
    assert out[1] == [T("*unclosed")]  # type: ignore[index]
    assert out[2] == [T("a*b*c")]  # type: ignore[index]
    assert out[3] == [T("snake_case_name")]  # type: ignore[index]
    assert out[4] == [T("* spaced *")]  # type: ignore[index]
    assert out[5] == [T("**")]  # type: ignore[index]


@needs_node
def test_tokenizer_does_not_span_newlines_and_keeps_emoji() -> None:
    out = _run("tokenize", ["*a\nb*", "Hi \U0001f60a *ok*\n\nnext"])
    assert out[0] == [T("*a\nb*")]  # type: ignore[index]
    assert out[1] == [T("Hi \U0001f60a "), {"t": "strong", "c": [T("ok")]}, T("\n\nnext")]  # type: ignore[index]


@needs_node
def test_zero_width_space_neutralized_markers_stay_literal() -> None:
    zw = "​"
    out = _run("tokenize", [f"{zw}*x{zw}*", f"a {zw}_y{zw}_ b"])
    assert out[0] == [T(f"{zw}*x{zw}*")]  # type: ignore[index]
    assert out[1] == [T(f"a {zw}_y{zw}_ b")]  # type: ignore[index]


@needs_node
def test_render_builds_text_nodes_never_html() -> None:
    root = _run("render", ["<script>alert(1)</script> *<b>x</b>*"])
    kids = root["children"]  # type: ignore[index]
    assert kids[0] == {"text": "<script>alert(1)</script> "}
    assert kids[1]["tag"] == "strong"
    assert kids[1]["children"] == [{"text": "<b>x</b>"}]
    assert "script" not in {k.get("tag") for k in kids}


@needs_node
def test_image_url_allowlist_matches_server() -> None:
    urls = [
        "https://cdn.shopify.com/s/files/1/x.jpg",
        "https://a.shopifycdn.com/x.png",
        "http://cdn.shopify.com/x.jpg",
        "https://cdn.shopify.com.evil.com/x.jpg",
        "https://cdn.shopify.com@evil.com/x.jpg",
        "javascript:alert(1)",
        "",
        None,
    ]
    assert _run("url", urls) == [True, True, False, False, False, False, False, False]


def test_wa_format_served_and_loaded_before_chats_js(client: TestClient) -> None:
    js = client.get("/admin/ui/wa_format.js")
    assert js.status_code == 200 and "tokenize" in js.text
    html = client.get("/admin/ui/chats.html").text
    assert html.index("wa_format.js") < html.index("chats.js")
    assert "white-space: pre-wrap" in client.get("/admin/ui/chats.css").text


def test_dom_builder_never_uses_innerhtml() -> None:
    src = WA_FORMAT.read_text(encoding="utf-8")
    assert "innerHTML" not in src and "outerHTML" not in src and "insertAdjacentHTML" not in src


def test_chats_js_renders_template_parts_safely(client: TestClient) -> None:
    js = client.get("/admin/ui/chats.js").text
    start = js.index("function renderBubble(entry)")
    end = js.index("function renderDateDivider")
    bubble = js[start:end]
    assert "renderWhatsAppText" in bubble
    assert "entry.header" in bubble and "entry.footer" in bubble and "entry.buttons" in bubble
    assert 'referrerPolicy = "no-referrer"' in bubble and 'loading = "lazy"' in bubble
    assert "isAllowedImageUrl" in bubble
    assert "innerHTML" not in bubble
    assert "3000" not in js


def test_thread_entries_key_folds_in_body_text_length(client: TestClient) -> None:
    js = client.get("/admin/ui/chats.js").text
    start = js.index("function threadEntriesKey(entries)")
    end = js.index("return entries.length", start)
    assert "e.text" in js[start:end] and ".length" in js[start:end]

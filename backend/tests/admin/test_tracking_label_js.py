import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
LABELS = STATIC / "tracking_label.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = """
const t = require(process.argv[1]);
let s = ""; process.stdin.on("data", d => s += d).on("end", () => {
  const job = JSON.parse(s);
  console.log(JSON.stringify(job.items.map(i =>
    job.op === "label" ? t.trackingStatusLabel(i) : t.relativeTime(i[0], i[1]))));
});
"""


def _run(op: str, items: list[object]) -> list[str]:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(LABELS)],
        input=json.dumps({"op": op, "items": items}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_node
def test_status_labels() -> None:
    items = [
        {"shipment_status": "in_transit", "tracking_number": "A"},
        {"shipment_status": "in_city", "tracking_number": "A"},
        {"shipment_status": "out_for_delivery", "tracking_number": "A"},
        {"shipment_status": "delivered", "tracking_number": "A"},
        {"shipment_status": "rto", "tracking_number": "A"},
        {"shipment_status": None, "tracking_number": "A"},
        {"shipment_status": None, "tracking_number": None},
        {"shipment_status": "weird", "tracking_number": "A"},
    ]
    assert _run("label", items) == [
        "In transit",
        "In your city",
        "Out for delivery",
        "Delivered",
        "Returned (RTO)",
        "Dispatched",
        "-",
        "In transit",
    ]


@needs_node
def test_relative_time() -> None:
    now = 1_800_000_000_000
    iso = lambda ms: datetime.fromtimestamp(ms / 1000, UTC).isoformat()  # noqa: E731
    cases = [
        [iso(now - 30_000), now],
        [iso(now - 40 * 60_000), now],
        [iso(now - 5 * 3_600_000), now],
        [iso(now - 3 * 86_400_000), now],
        [None, now],
    ]
    assert _run("rel", cases) == ["just now", "40 min ago", "5 h ago", "3 d ago", "never"]

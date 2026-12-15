"""The admin panel PUTs the whole controls document, so every control must be both loaded into
and saved from its input -- a field the panel forgets is silently reset on every save."""

from pathlib import Path

import pytest

STATIC = Path(__file__).parents[2] / "app" / "admin" / "static"
FIELDS = [
    ("c-backup-model", "llm_backup_model"),
    ("c-proactive", "proactive_shipping"),
    ("c-delayed-days", "delayed_transit_days"),
    ("c-size-change", "size_change"),
    ("c-templates-v2", "templates_v2"),
    ("c-template-fallback-image", "template_fallback_image_url"),
]


@pytest.mark.parametrize(("element_id", "field"), FIELDS)
def test_control_is_loaded_and_saved_by_the_panel(element_id: str, field: str) -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    assert f'id="{element_id}"' in html
    assert f'el("{element_id}")' in js
    assert f"c.{field}" in js  # loadControls fills the input
    assert f"{field}:" in js  # the save body sends it

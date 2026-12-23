import re

import pytest
from fastapi.testclient import TestClient

ASSETS = [
    "tokens.css",
    "base.css",
    "fonts/fraunces-var.woff2",
    "fonts/inter-var.woff2",
    "brand-mark.png",
]


@pytest.mark.parametrize("path", ASSETS)
def test_design_asset_served(client: TestClient, path: str) -> None:
    r = client.get(f"/admin/ui/{path}")
    assert r.status_code == 200
    assert len(r.content) > 100


def test_tokens_define_brand_palette(client: TestClient) -> None:
    css = client.get("/admin/ui/tokens.css").text.lower()
    for value in ("#63182f", "#8a5f5a", "#b08d57", "#ede2d0", "#f7f1ea", "#3d2f2a"):
        assert value in css


@pytest.mark.parametrize("path", ["tokens.css", "base.css"])
def test_css_has_no_external_urls(client: TestClient, path: str) -> None:
    css = client.get(f"/admin/ui/{path}").text
    assert not re.search(r"https?://|//fonts\.", css)

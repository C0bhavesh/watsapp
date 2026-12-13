import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.admin import template_cache as tc
from app.channels.whatsapp_templates import MetaTemplateDef, TemplateFetchError
from app.deps import get_container
from tests.admin.test_views import _seed_outbound_at, _thread_id_for, login
from tests.admin.test_whatsapp_creds import FULL

PHONE = "+919876500090"
COD = MetaTemplateDef(
    name="cod_confirmation",
    language="en",
    body="Hi {{customer_name}},\n\nConfirm *{{order_id}}*",
    header_format="IMAGE",
    footer="Thetavas",
    buttons=("Confirm Order", "Cancel Order"),
    named_params=("customer_name", "order_id"),
)


def _seed_catalog(fetched_ago: timedelta = timedelta(minutes=5)) -> None:
    snap = tc.CatalogSnapshot(
        templates={"cod_confirmation": {"en": COD}},
        fetched_at=datetime.now(UTC) - fetched_ago,
    )
    asyncio.run(get_container().config.set_plain(tc.CATALOG_KEY, snap.to_json()))


def _cod_payload(**extra: object) -> str:
    return json.dumps(
        {
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {"customer_name": "Suman", "order_id": "tavas7"},
            "buttons": ["order:confirm:g", "order:cancel:g"],
            **extra,
        }
    )


def _entry(client: TestClient) -> dict[str, object]:
    thread_id = _thread_id_for(client, PHONE)
    resp = client.get(f"/admin/conversations/{thread_id}")
    assert resp.status_code == 200
    return next(e for e in resp.json()["entries"] if e["type"] == "template_sent")


def test_entry_carries_rendered_fields_when_catalog_known(client: TestClient) -> None:
    login(client)
    _seed_catalog()
    _seed_outbound_at(
        PHONE,
        "gid://shopify/Order/fid1",
        _cod_payload(image_url="https://cdn.shopify.com/s/files/1/a.jpg"),
    )
    e = _entry(client)
    assert e["text"] == "Hi Suman,\n\nConfirm *tavas7*"
    assert e["header"] == {
        "format": "IMAGE",
        "text": None,
        "image_url": "https://cdn.shopify.com/s/files/1/a.jpg",
    }
    assert e["footer"] == "Thetavas"
    assert e["buttons"] == ["Confirm Order", "Cancel Order"]
    assert e["status"] == "queued"


def test_old_row_without_image_url_gets_placeholder_shape(client: TestClient) -> None:
    login(client)
    _seed_catalog()
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid2", _cod_payload())
    assert _entry(client)["header"] == {"format": "IMAGE", "text": None, "image_url": None}


def test_non_cdn_image_url_is_dropped_server_side(client: TestClient) -> None:
    login(client)
    _seed_catalog()
    _seed_outbound_at(
        PHONE, "gid://shopify/Order/fid3", _cod_payload(image_url="https://evil.example/x.jpg")
    )
    assert _entry(client)["header"]["image_url"] is None  # type: ignore[index]


def test_fallback_when_catalog_empty_or_template_unknown(client: TestClient) -> None:
    login(client)
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid4", _cod_payload())
    e = _entry(client)
    assert "header" not in e and "buttons" not in e and "footer" not in e
    assert "cod_confirmation" in str(e["text"]) or "Suman" in str(e["text"])


def test_stale_cache_served_when_meta_fails(client: TestClient, monkeypatch) -> None:
    login(client)
    _seed_catalog(fetched_ago=timedelta(hours=9))
    asyncio.run(_configure_whatsapp())

    async def boom(http: object, cfg: object) -> object:
        raise TemplateFetchError("meta error status=500")

    monkeypatch.setattr(tc, "fetch_template_catalog", boom)
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid5", _cod_payload())
    assert _entry(client)["footer"] == "Thetavas"


async def _configure_whatsapp() -> None:
    config = get_container().config
    for k in ("access_token", "app_secret", "verify_token"):
        await config.set_secret(f"whatsapp:{k}", FULL[k])
    for k in ("phone_number_id", "waba_id", "api_version"):
        await config.set_plain(f"whatsapp:{k}", FULL[k])


def test_refresh_requires_auth(client: TestClient) -> None:
    assert client.post("/admin/templates/refresh").status_code == 401


def test_refresh_not_configured_is_409(client: TestClient) -> None:
    login(client)
    r = client.post("/admin/templates/refresh")
    assert r.status_code == 409 and r.json()["ok"] is False


def test_refresh_success_populates_cache(client: TestClient, monkeypatch) -> None:
    login(client)
    asyncio.run(_configure_whatsapp())

    async def fake(http: object, cfg: object) -> object:
        return {"cod_confirmation": {"en": COD}}

    monkeypatch.setattr(tc, "fetch_template_catalog", fake)
    r = client.post("/admin/templates/refresh")
    assert r.status_code == 200 and r.json() == {"ok": True, "templates": 1}
    stored = tc.CatalogSnapshot.from_json(
        asyncio.run(get_container().config.get_plain(tc.CATALOG_KEY))
    )
    assert "cod_confirmation" in stored.templates


def test_refresh_failure_is_502_without_detail(client: TestClient, monkeypatch) -> None:
    login(client)
    asyncio.run(_configure_whatsapp())

    async def boom(http: object, cfg: object) -> object:
        raise TemplateFetchError("meta error status=401; message=EAAleaked")

    monkeypatch.setattr(tc, "fetch_template_catalog", boom)
    r = client.post("/admin/templates/refresh")
    assert r.status_code == 502
    assert "EAAleaked" not in r.text and r.json()["error"] == "template fetch failed"


def test_renderer_reads_the_key_the_webhook_actually_stores() -> None:
    # shopify_webhook.py writes template_params["image_url"]; tests/test_shopify_webhook.py asserts
    # it. If that key is ever renamed, this reader must follow (fidelity would silently regress).
    import inspect

    from app.admin import template_render
    from app.channels import shopify_webhook

    assert 'template_params["image_url"]' in inspect.getsource(shopify_webhook)
    assert '"image_url"' in inspect.getsource(template_render)


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        (
            "order_out_for_delivery",
            "Hi Suman, your Thetavas order tavas3733 is out for delivery today. Please keep your "
            "phone reachable so the courier can contact you.",
        ),
        (
            "order_delayed_in_transit",
            "Hi Suman, your Thetavas order tavas3733 is taking a little longer than usual to "
            "reach you. It is still on its way with the courier, and we are keeping track of it. "
            "If you have any questions, just reply to this message.",
        ),
    ],
)
def test_proactive_templates_render_their_approved_wording(template: str, expected: str) -> None:
    import json

    from app.admin.router import _template_message_text

    payload = json.dumps(
        {"template": template, "language": "en", "body_params": ["Suman", "tavas3733"]}
    )
    assert _template_message_text(payload) == expected

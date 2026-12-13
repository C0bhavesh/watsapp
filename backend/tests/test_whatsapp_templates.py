import httpx
import pytest

from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_templates import (
    MetaTemplateDef,
    TemplateFetchError,
    fetch_template_catalog,
    parse_template,
)

CFG = WhatsAppConfig(
    access_token="EAAsecrettoken123",
    app_secret="sec",
    verify_token="vtok",
    phone_number_id="123",
    waba_id="456",
    api_version="v23.0",
)

COD = {
    "name": "cod_confirmation",
    "language": "en",
    "status": "APPROVED",
    "category": "UTILITY",
    "components": [
        {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": ["x"]}},
        {
            "type": "BODY",
            "text": "Hi {{customer_name}},\n\n*Confirm* order {{order_id}} \U0001f60a",
            "example": {
                "body_text_named_params": [
                    {"param_name": "customer_name", "example": "A"},
                    {"param_name": "order_id", "example": "B"},
                ]
            },
        },
        {"type": "FOOTER", "text": "Thetavas"},
        {
            "type": "BUTTONS",
            "buttons": [
                {"type": "QUICK_REPLY", "text": "Confirm Order"},
                {"type": "QUICK_REPLY", "text": "Cancel Order"},
            ],
        },
    ],
}
SHIPPED = {
    "name": "order_shipped",
    "language": "en",
    "status": "APPROVED",
    "components": [{"type": "BODY", "text": "Hi {{1}}, order {{2}} shipped via {{3}}. {{4}}"}],
}
PENDING = {
    "name": "draft_t",
    "language": "en",
    "status": "PENDING",
    "components": [{"type": "BODY", "text": "x"}],
}


def client_with(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_parse_named_template_with_image_header_footer_buttons() -> None:
    d = parse_template(COD)
    assert d is not None
    assert d.name == "cod_confirmation" and d.language == "en"
    assert d.header_format == "IMAGE" and d.header_text is None
    assert d.footer == "Thetavas"
    assert d.buttons == ("Confirm Order", "Cancel Order")
    assert d.named_params == ("customer_name", "order_id")
    assert "\n\n*Confirm*" in d.body


def test_parse_positional_template_has_no_named_params() -> None:
    d = parse_template(SHIPPED)
    assert d is not None
    assert d.named_params == ()
    assert d.header_format is None and d.buttons == () and d.footer is None


def test_parse_text_header_keeps_text() -> None:
    item = {
        "name": "t",
        "language": "en",
        "status": "APPROVED",
        "components": [
            {"type": "HEADER", "format": "TEXT", "text": "Order update"},
            {"type": "BODY", "text": "b"},
        ],
    }
    d = parse_template(item)
    assert d is not None and d.header_format == "TEXT" and d.header_text == "Order update"


@pytest.mark.parametrize(
    "item",
    [
        PENDING,
        {"name": "x", "language": "en", "status": "APPROVED", "components": []},
        {"name": "x", "language": "en", "status": "APPROVED"},
        {"language": "en", "status": "APPROVED", "components": [{"type": "BODY", "text": "b"}]},
    ],
)
def test_parse_rejects_unusable_items(item: dict[str, object]) -> None:
    assert parse_template(item) is None


def test_def_round_trips_through_dict() -> None:
    d = parse_template(COD)
    assert d is not None
    assert MetaTemplateDef.from_dict(d.to_dict()) == d
    assert MetaTemplateDef.from_dict({"junk": 1}) is None


async def test_fetch_keeps_only_approved_and_groups_by_language() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers["Authorization"]
        seen["fields"] = request.url.params["fields"]
        seen["limit"] = request.url.params["limit"]
        return httpx.Response(200, json={"data": [COD, SHIPPED, PENDING]})

    catalog = await fetch_template_catalog(client_with(handler), CFG)
    assert seen["path"] == "/v23.0/456/message_templates"
    assert seen["auth"] == "Bearer EAAsecrettoken123"
    assert seen["fields"] == "name,language,status,category,components"
    assert seen["limit"] == "100"
    assert set(catalog) == {"cod_confirmation", "order_shipped"}
    assert catalog["order_shipped"]["en"].body.startswith("Hi {{1}}")


async def test_fetch_follows_paging_cursor_not_next_url() -> None:
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        after = request.url.params.get("after")
        calls.append(after)
        assert request.url.host == "graph.facebook.com"
        if after is None:
            return httpx.Response(
                200,
                json={
                    "data": [COD],
                    "paging": {
                        "cursors": {"after": "CUR1"},
                        "next": "https://graph.facebook.com/x?access_token=LEAK",
                    },
                },
            )
        return httpx.Response(200, json={"data": [SHIPPED]})

    catalog = await fetch_template_catalog(client_with(handler), CFG)
    assert calls == [None, "CUR1"]
    assert set(catalog) == {"cod_confirmation", "order_shipped"}


async def test_fetch_caps_pages() -> None:
    n = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(
            200, json={"data": [], "paging": {"cursors": {"after": "again"}, "next": "https://x"}}
        )

    await fetch_template_catalog(client_with(handler), CFG)
    assert n["calls"] == 10


async def test_fetch_error_redacts_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "error": {
                    "code": 190,
                    "type": "OAuthException",
                    "message": "Invalid OAuth access token EAAsecrettoken123 and EAAother999",
                }
            },
        )

    with pytest.raises(TemplateFetchError) as exc:
        await fetch_template_catalog(client_with(handler), CFG)
    text = str(exc.value)
    assert "190" in text
    assert "EAAsecrettoken123" not in text and "EAAother999" not in text


async def test_fetch_transport_error_has_type_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom https://graph.facebook.com/?access_token=LEAK")

    with pytest.raises(TemplateFetchError) as exc:
        await fetch_template_catalog(client_with(handler), CFG)
    assert "ConnectError" in str(exc.value)
    assert "LEAK" not in str(exc.value)


@pytest.mark.parametrize("payload", [[1, 2], {"data": "nope"}, {"x": 1}])
async def test_fetch_unexpected_shape_raises(payload: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(TemplateFetchError):
        await fetch_template_catalog(client_with(handler), CFG)


async def test_fetch_non_json_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>")

    with pytest.raises(TemplateFetchError):
        await fetch_template_catalog(client_with(handler), CFG)

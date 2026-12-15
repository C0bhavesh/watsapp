import json
import logging

import httpx
import pytest

from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_sender import (
    OPS_ALERT_TEMPLATE,
    SendResult,
    WhatsAppSendError,
    send_buttons,
    send_list,
    send_ops_alert,
    send_template,
    send_text,
    send_typing_indicator,
)

CFG = WhatsAppConfig(
    access_token="tok",
    app_secret="sec",
    verify_token="vtok",
    phone_number_id="123",
    waba_id="456",
    api_version="v23.0",
)


def client_with(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_send_text_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://graph.facebook.com/v23.0/123/messages"
        assert request.headers["Authorization"] == "Bearer tok"
        body = json.loads(request.read())
        assert body == {
            "messaging_product": "whatsapp",
            "to": "919999999999",
            "type": "text",
            "text": {"body": "hi there"},
        }
        return httpx.Response(200, json={"messages": [{"id": "wamid.123"}]})

    result = await send_text(client_with(handler), CFG, "919999999999", "hi there")
    assert result == SendResult(ok=True, status_code=200, wamid="wamid.123", error=None)


async def test_send_text_4xx_is_not_ok_not_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    result = await send_text(client_with(handler), CFG, "919999999999", "hi")
    assert result.ok is False
    assert result.status_code == 401
    assert result.wamid is None


async def test_network_error_raises_whatsapp_send_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(WhatsAppSendError):
        await send_text(client_with(handler), CFG, "919999999999", "hi")


@pytest.mark.parametrize(
    ("exc", "expected_connect_phase"),
    [
        # Connect-phase: the request was NEVER written, so nothing reached Meta -> retryable.
        # PoolTimeout belongs here too (no connection was ever acquired from the pool).
        (httpx.ConnectError("connection refused"), True),
        (httpx.ConnectTimeout("connect timed out"), True),
        (httpx.PoolTimeout("no connection from pool"), True),
        # Ambiguous: the request may already be in flight / written -> terminal, never resent.
        (httpx.ReadTimeout("read timed out"), False),
        (httpx.WriteTimeout("write timed out"), False),
        (httpx.RemoteProtocolError("server disconnected"), False),
        # A LocalProtocolError is NOT treated as connect-phase (stays terminal) -- we do not
        # attempt to prove nothing was sent for it.
        (httpx.LocalProtocolError("bad local request"), False),
    ],
)
async def test_post_message_sets_connect_phase_by_error_type(
    exc: httpx.HTTPError, expected_connect_phase: bool
) -> None:
    # _post_message must flag ONLY connect-phase failures (ConnectError/ConnectTimeout/PoolTimeout
    # -- the request was never written, nothing reached Meta) as connect_phase=True (retryable).
    # Every other transport error (read/write timeout, remote/local protocol error) is ambiguous
    # (connect_phase=False), so the scheduled drain treats it as a terminal, never-resent send.
    # This pins the isinstance line against regression -- the outbox sweep tests only replicate the
    # mapping via a helper, they do not exercise the sender itself.
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    with pytest.raises(WhatsAppSendError) as excinfo:
        await send_text(client_with(handler), CFG, "919999999999", "hi")
    assert excinfo.value.connect_phase is expected_connect_phase
    assert excinfo.value.__cause__ is exc


async def test_send_typing_indicator_posts_read_receipt_with_typing() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers["Authorization"]
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"success": True})

    result = await send_typing_indicator(client_with(handler), CFG, "wamid.inbound.1")

    assert result is None
    assert captured["url"] == "https://graph.facebook.com/v23.0/123/messages"
    assert captured["auth"] == "Bearer tok"
    assert captured["body"] == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.inbound.1",
        "typing_indicator": {"type": "text"},
    }


async def test_send_typing_indicator_swallows_4xx_without_raising_or_leaking_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"error": {"message": "Invalid OAuth access token EAABADBIGTOKEN123"}}
        )

    with caplog.at_level(logging.WARNING, logger="app.channels.whatsapp_sender"):
        result = await send_typing_indicator(client_with(handler), CFG, "wamid.x")

    assert result is None  # never raises on a >=400 response
    assert "EAABADBIGTOKEN123" not in caplog.text


async def test_send_typing_indicator_swallows_transport_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    with caplog.at_level(logging.WARNING, logger="app.channels.whatsapp_sender"):
        result = await send_typing_indicator(client_with(handler), CFG, "wamid.x")

    assert result is None  # never raises past the caller


async def test_send_template_builds_named_body_and_button_components() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"messages": [{"id": "wamid.T1"}]})

    await send_template(
        client_with(handler),
        CFG,
        "919999999999",
        "cod_confirmation",
        "en",
        body_params={"customer_name": "Suman", "order_id": "tavas3733", "product_amount": "949"},
        button_payloads=["order:confirm:gid://1", "order:cancel:gid://1"],
    )
    template = captured["body"]["template"]
    assert template["name"] == "cod_confirmation"
    assert template["language"] == {"code": "en"}
    body_component = next(c for c in template["components"] if c["type"] == "body")
    # Named params: Meta requires parameter_name on each body parameter object for a named template.
    assert body_component["parameters"] == [
        {"type": "text", "parameter_name": "customer_name", "text": "Suman"},
        {"type": "text", "parameter_name": "order_id", "text": "tavas3733"},
        {"type": "text", "parameter_name": "product_amount", "text": "949"},
    ]
    button_components = [c for c in template["components"] if c["type"] == "button"]
    assert button_components[0]["index"] == "0"
    assert button_components[0]["parameters"][0]["payload"] == "order:confirm:gid://1"
    assert button_components[1]["index"] == "1"
    # No header image supplied -> no header component.
    assert not any(c["type"] == "header" for c in template["components"])


async def test_send_template_builds_positional_body_params() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"messages": [{"id": "wamid.T2"}]})

    await send_template(
        client_with(handler),
        CFG,
        "919999999999",
        "cod_confirmmsg",
        "en",
        body_params=["Bhavesh", "tavas3733"],
    )
    template = captured["body"]["template"]
    assert template["name"] == "cod_confirmmsg"
    body_component = next(c for c in template["components"] if c["type"] == "body")
    # Positional params: NO parameter_name key, order preserved.
    assert body_component["parameters"] == [
        {"type": "text", "text": "Bhavesh"},
        {"type": "text", "text": "tavas3733"},
    ]


async def test_send_template_prepends_image_header_when_url_supplied() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"messages": [{"id": "wamid.T2"}]})

    await send_template(
        client_with(handler),
        CFG,
        "919999999999",
        "cod_confirmation",
        "en",
        body_params={"customer_name": "Suman"},
        button_payloads=["order:confirm:gid://1"],
        header_image_url="https://cdn.shopify.com/s/files/1/x.jpg",
    )
    components = captured["body"]["template"]["components"]
    header = next(c for c in components if c["type"] == "header")
    assert header["parameters"] == [
        {"type": "image", "image": {"link": "https://cdn.shopify.com/s/files/1/x.jpg"}}
    ]
    # Header comes before body, which comes before the buttons (Meta component ordering).
    assert [c["type"] for c in components] == ["header", "body", "button"]


async def test_send_template_adds_url_button_suffix() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"messages": [{"id": "wamid.U1"}]})

    await send_template(
        client_with(handler),
        CFG,
        "+919800000001",
        "v2_dispatched",
        "hi",
        {"customer_name": "Priya", "order_id": "#1", "courier_name": "Delhivery"},
        url_button_suffix="1234567890123",
    )
    template = captured["body"]["template"]
    assert template["language"] == {"code": "hi"}
    assert template["components"][-1] == {
        "type": "button",
        "sub_type": "url",
        "index": "0",
        "parameters": [{"type": "text", "text": "1234567890123"}],
    }


async def test_send_template_drops_non_https_header_image() -> None:
    # Defense-in-depth: the shared low-level sender must not forward an unvalidated header URL to
    # Meta. Callers already https-check upstream, but a future caller passing a non-https URL must
    # degrade to "no header" (send stays valid), never raise, never reach Meta with a bad link.
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"messages": [{"id": "wamid.T3"}]})

    result = await send_template(
        client_with(handler),
        CFG,
        "919999999999",
        "cod_confirmation",
        "en",
        body_params={"customer_name": "Suman"},
        button_payloads=["order:confirm:gid://1"],
        header_image_url="http://insecure.example/x.jpg",
    )
    assert result.ok is True
    components = captured["body"]["template"]["components"]
    # The non-https URL was dropped: no header component, body + button still present.
    assert not any(c["type"] == "header" for c in components)
    assert [c["type"] for c in components] == ["body", "button"]


async def test_error_body_does_not_leak_bearer_token() -> None:
    # Meta OAuth errors routinely echo the offending token in the message text.
    leaky = {
        "error": {
            "message": "Invalid OAuth access token EAAsecrettoken123456789",
            "type": "OAuthException",
            "code": 190,
            "error_subcode": 460,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json=leaky)

    result = await send_text(client_with(handler), CFG, "919999999999", "hi")
    assert result.ok is False
    assert result.status_code == 401
    assert result.error is not None
    assert "EAAsecrettoken123456789" not in result.error
    # Structured code/type/subcode are safe to keep for diagnostics.
    assert "190" in result.error


async def test_error_body_redacts_configured_access_token() -> None:
    cfg = WhatsAppConfig(
        access_token="my-secret-access-token",
        app_secret="sec",
        verify_token="vtok",
        phone_number_id="123",
        waba_id="456",
        api_version="v23.0",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "bad token my-secret-access-token", "code": 100}}
        )

    result = await send_text(client_with(handler), cfg, "919999999999", "hi")
    assert result.error is not None
    assert "my-secret-access-token" not in result.error


async def test_non_json_error_body_falls_back_to_placeholder() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="<html>Internal Server Error EAAtoken</html>")

    result = await send_text(client_with(handler), CFG, "919999999999", "hi")
    assert result.ok is False
    assert result.error == "non-JSON error response"


async def test_2xx_non_json_body_degrades_to_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    result = await send_text(client_with(handler), CFG, "919999999999", "hi")
    assert result == SendResult(ok=True, status_code=200, wamid=None, error=None)


@pytest.mark.parametrize(
    "body",
    [
        {"messages": "not-a-list"},
        {"messages": [1]},
        {"messages": [{}]},
        {},
        [],
    ],
)
async def test_2xx_unexpected_shape_degrades_to_ok(body: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    result = await send_text(client_with(handler), CFG, "919999999999", "hi")
    assert result.ok is True
    assert result.status_code == 200
    assert result.wamid is None
    assert result.error is None


async def test_send_buttons_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        assert body["interactive"]["type"] == "button"
        assert body["interactive"]["action"]["buttons"] == [
            {"type": "reply", "reply": {"id": "order:cancel:confirm:1", "title": "Yes, cancel"}},
            {"type": "reply", "reply": {"id": "order:cancel:abort:1", "title": "No, keep it"}},
        ]
        return httpx.Response(200, json={"messages": [{"id": "wamid.B1"}]})

    result = await send_buttons(
        client_with(handler),
        CFG,
        "919999999999",
        "Cancel this order?",
        [("order:cancel:confirm:1", "Yes, cancel"), ("order:cancel:abort:1", "No, keep it")],
    )
    assert result.ok is True


async def test_send_buttons_rejects_too_many() -> None:
    with pytest.raises(ValueError):
        await send_buttons(
            client_with(lambda r: httpx.Response(200, json={})),
            CFG,
            "9199",
            "x",
            [("a", "A"), ("b", "B"), ("c", "C"), ("d", "D")],
        )


async def test_send_buttons_rejects_long_title() -> None:
    with pytest.raises(ValueError):
        await send_buttons(
            client_with(lambda r: httpx.Response(200, json={})),
            CFG,
            "9199",
            "x",
            [("a", "This title is definitely way too long")],
        )


async def test_send_ops_alert_sends_one_positional_param_as_template() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OPS"}]})

    async with client_with(handler) as http:
        result = await send_ops_alert(http, CFG, "+919925491610", "Webhook errors:\n 5 in\t10 min")

    assert result.ok and result.wamid == "wamid.OPS"
    body = seen["body"]
    assert body["type"] == "template"
    assert body["template"]["name"] == OPS_ALERT_TEMPLATE == "ops_alert_v2"
    assert body["template"]["language"] == {"code": "en"}
    components = body["template"]["components"]
    assert [c["type"] for c in components] == ["body"]
    params = components[0]["parameters"]
    assert params == [{"type": "text", "text": "Webhook errors: 5 in 10 min"}]


async def test_send_ops_alert_collapses_spaces_before_capping_at_300() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OPS"}]})

    raw = "a" + " " * 80 + "b" * 319
    assert len(raw) == 400
    async with client_with(handler) as http:
        await send_ops_alert(http, CFG, "+919925491610", raw)

    text = seen["body"]["template"]["components"][0]["parameters"][0]["text"]
    assert len(text) == 300
    assert text == "a " + "b" * 298


ROWS = [("menu:track", "Track my order"), ("menu:team", "Talk to the team")]


async def test_send_list_posts_an_interactive_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        assert body == {
            "messaging_product": "whatsapp",
            "to": "919999999999",
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": "How can we help?"},
                "action": {
                    "button": "Choose an option",
                    "sections": [
                        {
                            "title": "Menu",
                            "rows": [
                                {"id": "menu:track", "title": "Track my order"},
                                {"id": "menu:team", "title": "Talk to the team"},
                            ],
                        }
                    ],
                },
            },
        }
        return httpx.Response(200, json={"messages": [{"id": "wamid.list"}]})

    result = await send_list(
        client_with(handler),
        CFG,
        "919999999999",
        "How can we help?",
        "Choose an option",
        "Menu",
        ROWS,
    )
    assert result == SendResult(ok=True, status_code=200, wamid="wamid.list", error=None)


@pytest.mark.parametrize(
    ("button", "section", "rows"),
    [
        ("x" * 21, "Menu", ROWS),
        ("Choose", "x" * 25, ROWS),
        ("Choose", "Menu", [("menu:a", "x" * 25)]),
        ("Choose", "Menu", []),
        ("Choose", "Menu", [(f"menu:{i}", "row") for i in range(11)]),
    ],
)
async def test_send_list_rejects_meta_limit_breaches(
    button: str, section: str, rows: list[tuple[str, str]]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not post")

    with pytest.raises(ValueError):
        await send_list(client_with(handler), CFG, "919999999999", "body", button, section, rows)

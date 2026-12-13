import json

from app.admin.template_render import (
    neutralize_value,
    render_template_message,
    safe_header_image_url,
)
from app.channels.whatsapp_templates import MetaTemplateDef

ZW = "\u200b"
SHIPPED = MetaTemplateDef(
    name="order_shipped",
    language="en",
    body="Hi {{1}},\n\nOrder *{{2}}* shipped via {{3}}. Track: {{4}}",
)
COD = MetaTemplateDef(
    name="cod_confirmation",
    language="en",
    body="Hi {{customer_name}}, confirm {{order_id}}",
    header_format="IMAGE",
    footer="Thetavas",
    buttons=("Confirm Order", "Cancel Order"),
    named_params=("customer_name", "order_id"),
)
CATALOG = {"order_shipped": {"en": SHIPPED}, "cod_confirmation": {"en": COD}}


def _payload(**kw: object) -> str:
    return json.dumps(kw)


def test_positional_substitution_keeps_paragraphs_and_markers() -> None:
    r = render_template_message(
        CATALOG,
        _payload(
            template="order_shipped",
            language="en",
            body_params=["Asha", "tavas9", "Delhivery", "u"],
        ),
    )
    assert r is not None
    assert r.text == "Hi Asha,\n\nOrder *tavas9* shipped via Delhivery. Track: u"
    assert r.header_format is None and r.buttons == ()
    assert r.entry_fields() == {"header": None, "footer": None, "buttons": []}


def test_named_substitution_header_footer_buttons() -> None:
    r = render_template_message(
        CATALOG,
        _payload(
            template="cod_confirmation",
            language="en",
            body_params={"customer_name": "Asha", "order_id": "tavas9"},
            image_url="https://cdn.shopify.com/s/files/1/x.jpg",
        ),
    )
    assert r is not None
    assert r.text == "Hi Asha, confirm tavas9"
    assert r.entry_fields() == {
        "header": {
            "format": "IMAGE",
            "text": None,
            "image_url": "https://cdn.shopify.com/s/files/1/x.jpg",
        },
        "footer": "Thetavas",
        "buttons": ["Confirm Order", "Cancel Order"],
    }


def test_image_header_without_usable_url_gives_placeholder_shape() -> None:
    for url in (None, "http://cdn.shopify.com/x.jpg", "https://evil.example/x.jpg"):
        extra = {} if url is None else {"image_url": url}
        r = render_template_message(
            CATALOG,
            _payload(
                template="cod_confirmation",
                language="en",
                body_params={"customer_name": "A", "order_id": "B"},
                **extra,
            ),
        )
        assert r is not None
        assert r.entry_fields()["header"] == {"format": "IMAGE", "text": None, "image_url": None}


def test_header_image_url_key_fallback() -> None:
    r = render_template_message(
        CATALOG,
        _payload(
            template="cod_confirmation",
            language="en",
            body_params={"customer_name": "A", "order_id": "B"},
            header_image_url="https://cdn.shopify.com/a.jpg",
        ),
    )
    assert r is not None and r.header_image_url == "https://cdn.shopify.com/a.jpg"


def test_missing_and_extra_params_degrade_without_raising() -> None:
    r = render_template_message(
        CATALOG, _payload(template="order_shipped", language="en", body_params=["Asha"])
    )
    assert r is not None and r.text.startswith("Hi Asha,") and "{{2}}" in r.text
    r2 = render_template_message(
        CATALOG,
        _payload(
            template="order_shipped", language="en", body_params=["a", "b", "c", "d", "e", "f"]
        ),
    )
    assert r2 is not None and "Track: d" in r2.text


def test_unknown_template_malformed_and_odd_shapes_return_none() -> None:
    assert (
        render_template_message(
            CATALOG, _payload(template="gone", language="en", body_params=["a"])
        )
        is None
    )
    assert render_template_message(CATALOG, "not json") is None
    assert render_template_message(CATALOG, "null") is None
    assert render_template_message(CATALOG, "[]") is None
    assert render_template_message(CATALOG, _payload(language="en")) is None
    assert (
        render_template_message(
            CATALOG, _payload(template="order_shipped", language="en", body_params="oops")
        )
        is None
    )
    assert render_template_message({}, _payload(template="order_shipped", language="en")) is None


def test_language_primary_subtag_match() -> None:
    cat = {"order_shipped": {"en_US": SHIPPED}}
    r = render_template_message(
        cat, _payload(template="order_shipped", language="en", body_params=["a", "b", "c", "d"])
    )
    assert r is not None


def test_hostile_values_stay_inert() -> None:
    r = render_template_message(
        CATALOG,
        _payload(
            template="order_shipped",
            language="en",
            body_params=["<script>alert(1)</script>", "*x*\n\n_y_", "~z~ `c`", "{{2}}" * 100],
        ),
    )
    assert r is not None
    # newlines inside values collapsed; markers neutralized; placeholders not re-substituted
    assert "*x*" not in r.text and "_y_" not in r.text and "~z~" not in r.text
    assert f"{ZW}*x{ZW}*" in r.text
    assert "Hi <script>alert(1)</script>," in r.text  # kept as text; frontend uses text nodes
    assert r.text.count("{{2}}") == 40 and "tavas" not in r.text
    assert "\n\n_" not in r.text


def test_value_length_cap_and_control_chars() -> None:
    out = neutralize_value("a" * 500)
    assert len(out) == 200
    assert neutralize_value("x\x00y\r\n\tz") == "xy z"
    assert neutralize_value(12345) == "12345"
    assert neutralize_value("a_b") == f"a{ZW}_b"


def test_bidi_override_and_isolate_chars_stripped() -> None:
    assert neutralize_value("A\u202esha\u2066 B\u2069\u202a\u202d") == "Asha B"


def test_safe_header_image_url_allowlist() -> None:
    ok = [
        "https://cdn.shopify.com/s/files/1/x.jpg",
        "https://shop.shopify.com/a.png",
        "https://cdn.shopifycdn.com/a.png",
    ]
    bad = [
        "http://cdn.shopify.com/x.jpg",
        "https://cdn.shopify.com.evil.com/x.jpg",
        "https://evil-shopify.com/x.jpg",
        "https://cdn.shopify.com@evil.com/x.jpg",
        "javascript:alert(1)",
        "",
        None,
        5,
        "https://cdn.shopify.com/" + "a" * 2100,
    ]
    for url in ok:
        assert safe_header_image_url(url) == url
    for url in bad:
        assert safe_header_image_url(url) is None


def test_safe_header_image_url_rejects_parser_differential_bypasses() -> None:
    bad = [
        "https://evil.com\\@cdn.shopify.com/x.jpg",
        "https://u:p@cdn.shopify.com/x.jpg",
        "https://u@cdn.shopify.com/x.jpg",
        "https://cdn.shopify.com:99999/x.jpg",
        "https://cdn.shopify.com:443/x.jpg",
        "https://cdn.shopify.com/x .jpg",
        "https://cdn.shopify.com/x\n.jpg",
        "https://cdn.shopify.com/x\t.jpg",
        "https://cdn.shopify.com/x\x00.jpg",
        " https://cdn.shopify.com/x.jpg",
    ]
    for url in bad:
        assert safe_header_image_url(url) is None, url
    ok = "https://cdn.shopify.com/s/files/1/x.jpg?v=1"
    assert safe_header_image_url(ok) == ok

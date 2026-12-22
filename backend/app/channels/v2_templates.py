import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from app.channels.copy import EMPTY_PARAM_PLACEHOLDER
from app.core.address_rules import address_line
from app.core.language_pref import Lang
from app.core.rto_reason import RtoReason
from app.shopify.models import ShippingAddress, is_zero_amount

V2_ADDRESS = "v2_address"
V2_PINCODE_WARNING = "v2_pincode_warning"
V2_PREPAID = "v2_prepaid"
V2_COD = "v2_cod"
V2_DISPATCHED = "v2_dispatched"
V2_OUT_FOR_DELIVERY = "v2_out_for_delivery"
V2_DELIVERED = "v2_delivered"
V2_DELAYED = "v2_delayed"
V2_IN_CITY = "v2_in_city"
V2_RTO = "v2_rto"

# Above this (in rupees) an order amount is treated as corrupt: format_amount raises ValueError so
# the caller falls back to the v1 payload instead of rendering a nonsense or enormous number.
MAX_ORDER_AMOUNT = Decimal(10_000_000)
# The tracking-button URL suffix: a plain AWB only, so nothing else can be spliced into the URL.
_AWB_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


@dataclass(frozen=True)
class ItemFacts:
    title: str
    color: str | None
    size: str | None
    quantity: int


@dataclass(frozen=True)
class OrderFacts:
    customer_name: str
    order_name: str
    is_cod: bool
    amount: str
    items: tuple[ItemFacts, ...]


def _safe(value: str | None) -> str:
    cleaned = " ".join((value or "").split())
    return cleaned or EMPTY_PARAM_PLACEHOLDER


def _group_indian(digits: str) -> str:
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    parts: list[str] = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join([*parts, tail])


def format_amount(amount: str) -> str:
    """Indian-grouped rupees ("1,25,000.50"). Unparseable text passes through as display text;
    a non-finite amount or one beyond MAX_ORDER_AMOUNT raises ValueError."""
    try:
        value = Decimal(amount.strip())
    except (InvalidOperation, AttributeError):
        return _safe(amount)
    # copy_abs, not abs(): abs() applies the context and overflows on e.g. "1e999999999".
    if not value.is_finite() or value.copy_abs() > MAX_ORDER_AMOUNT:
        raise ValueError("order amount out of range")
    sign = "-" if value < 0 else ""
    whole, _, frac = f"{abs(value):.2f}".partition(".")
    suffix = "" if frac == "00" else f".{frac}"
    return f"{sign}{_group_indian(whole)}{suffix}"


def product_label(items: Sequence[ItemFacts], lang: Lang) -> str:
    if not items:
        return EMPTY_PARAM_PLACEHOLDER
    extra = len(items) - 1
    if extra <= 0:
        return items[0].title
    more = f"(+{extra} और आइटम)" if lang == "hi" else f"(+{extra} more items)"
    return f"{items[0].title} {more}"


def payment_line(is_cod: bool, amount: str, lang: Lang) -> str:
    shown = format_amount(amount)
    # A COD order whose outstanding is exactly zero (fully paid in advance yet COD-charged/tagged)
    # is treated as non-COD-due: it gets the prepaid "already paid" line below, never a nonsensical
    # "keep ₹0 cash ready" prompt (owner decision 2026-12-22).
    if is_cod and not is_zero_amount(amount):
        if lang == "hi":
            return f"कृपया ₹{shown} कैश तैयार रखें (कैश ऑन डिलीवरी)"
        return f"Please keep ₹{shown} cash ready (Cash on Delivery)"
    if lang == "hi":
        return "पेमेंट हो चुका है, डिलीवरी पर कुछ नहीं देना है"
    return "Already paid, nothing to pay at delivery"


def build_payload(
    template: str,
    lang: Lang,
    params_en: dict[str, str],
    params_hi: dict[str, str],
    *,
    image_url: str | None = None,
    fallback_image_url: str | None = None,
    buttons: Sequence[str] = (),
    url_suffix: str | None = None,
) -> dict[str, object]:
    en = {key: _safe(val) for key, val in params_en.items()}
    hi = {key: _safe(val) for key, val in params_hi.items()}
    payload: dict[str, object] = {
        "template": template,
        "language": lang,
        "body_params": hi if lang == "hi" else en,
        "body_params_hi": hi,
    }
    # Meta rejects image-header templates without an image, so the fallback
    # doubles as the image when no product image is available.
    effective_image = image_url or fallback_image_url
    if effective_image:
        payload["image_url"] = effective_image
    if fallback_image_url:
        payload["fallback_image_url"] = fallback_image_url
    if buttons:
        payload["buttons"] = list(buttons)
    if url_suffix:
        payload["url_suffix"] = url_suffix
    return payload


def _first(items: Sequence[ItemFacts]) -> ItemFacts | None:
    return items[0] if items else None


def _item_params(facts: OrderFacts, lang: Lang) -> dict[str, str]:
    first = _first(facts.items)
    return {
        "customer_name": facts.customer_name,
        "order_id": facts.order_name,
        "product_name": product_label(facts.items, lang),
        "product_color": (first.color if first else None) or "",
        "product_size": (first.size if first else None) or "",
        "total_quantity": str(sum(item.quantity for item in facts.items)),
    }


def new_order_params(facts: OrderFacts) -> tuple[dict[str, str], dict[str, str]]:
    amount = format_amount(facts.amount)
    en = {**_item_params(facts, "en"), "order_amount": amount}
    hi = {**_item_params(facts, "hi"), "order_amount": amount}
    return _normalise(en), _normalise(hi)


def delivered_params(facts: OrderFacts) -> tuple[dict[str, str], dict[str, str]]:
    return _normalise(_item_params(facts, "en")), _normalise(_item_params(facts, "hi"))


def dispatched_params(
    customer_name: str, order_name: str, courier: str
) -> tuple[dict[str, str], dict[str, str]]:
    params = _normalise(
        {"customer_name": customer_name, "order_id": order_name, "courier_name": courier}
    )
    return params, dict(params)


def delayed_params(
    customer_name: str, order_name: str, courier: str
) -> tuple[dict[str, str], dict[str, str]]:
    return dispatched_params(customer_name, order_name, courier)


def out_for_delivery_params(
    customer_name: str, order_name: str, is_cod: bool, amount: str
) -> tuple[dict[str, str], dict[str, str]]:
    base = {"customer_name": customer_name, "order_id": order_name}
    en = _normalise({**base, "payment_line": payment_line(is_cod, amount, "en")})
    hi = _normalise({**base, "payment_line": payment_line(is_cod, amount, "hi")})
    return en, hi


# A checkout city is customer-controlled: cap it and, if it carries anything beyond letters, digits
# and whitespace, reduce it to title-cased words so no markup/formatting can reach the template.
_CITY_MAX = 64
_CITY_ODD_RE = re.compile(r"[^\w\s]", re.UNICODE)
# ad2ship renders the expected date as "Dec 20, 2026" (see ad2ship._parse_scan_date). Keep it only
# when it matches that exact shape and is short; otherwise fall back to "very soon" / "जल्द ही".
_DELIVERY_DATE_MAX = 32
_DELIVERY_DATE_FORMAT = "%b %d, %Y"


def _clean_city(city: str) -> str:
    text = " ".join(html.unescape(city or "").split())
    if _CITY_ODD_RE.search(text):
        text = " ".join(re.findall(r"\w+", text, re.UNICODE)).title()
    return text[:_CITY_MAX]


def _valid_delivery_date(expected_date: str | None) -> str | None:
    text = " ".join(html.unescape(expected_date or "").split())
    if not text or len(text) > _DELIVERY_DATE_MAX:
        return None
    try:
        datetime.strptime(text, _DELIVERY_DATE_FORMAT)
    except ValueError:
        return None
    return text


def in_city_params(
    customer_name: str, order_name: str, city: str, expected_date: str | None
) -> tuple[dict[str, str], dict[str, str]]:
    base = {"customer_name": customer_name, "order_id": order_name, "city_name": _clean_city(city)}
    date_text = _valid_delivery_date(expected_date)
    en = _normalise({**base, "delivery_date": date_text or "very soon"})
    hi = _normalise({**base, "delivery_date": date_text or "जल्द ही"})
    return en, hi


def rto_params(
    customer_name: str, order_name: str, reason: RtoReason
) -> tuple[dict[str, str], dict[str, str]]:
    base = {"customer_name": customer_name, "order_id": order_name}
    return (
        _normalise({**base, "rto_reason": reason.en}),
        _normalise({**base, "rto_reason": reason.hi}),
    )


def address_params(
    customer_name: str, order_name: str, address: ShippingAddress
) -> tuple[dict[str, str], dict[str, str]]:
    params = _normalise(
        {
            "customer_name": customer_name,
            "order_id": order_name,
            "address_line": address_line(address),
            "city_name": _clean_city(address.city or ""),
            "state_name": address.province or "",
            "pincode": address.zip or "",
            "phone_number": address.phone or "",
        }
    )
    return params, dict(params)


def pincode_warning_params(
    customer_name: str, order_name: str, address: ShippingAddress
) -> tuple[dict[str, str], dict[str, str]]:
    params = _normalise(
        {
            "customer_name": customer_name,
            "order_id": order_name,
            "pincode": address.zip or "",
            "city_name": _clean_city(address.city or ""),
        }
    )
    return params, dict(params)


def awb_for(tracking_number: str | None, tracking_url: str | None) -> str | None:
    """The AWB for the tracking button's URL suffix, or None unless it is 1-64 letters, digits
    or dashes."""
    candidate: str | None = None
    if tracking_number and tracking_number.strip():
        candidate = tracking_number.strip()
    elif tracking_url:
        try:
            path = urlparse(tracking_url).path
        except ValueError:
            return None
        segments = [seg for seg in path.split("/") if seg]
        candidate = segments[-1] if segments else None
    if candidate is None or _AWB_RE.fullmatch(candidate) is None:
        return None
    return candidate


def _normalise(params: dict[str, str]) -> dict[str, str]:
    return {key: _safe(val) for key, val in params.items()}

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from app.channels.copy import EMPTY_PARAM_PLACEHOLDER
from app.core.language_pref import Lang

V2_PREPAID = "v2_prepaid"
V2_COD = "v2_cod"
V2_DISPATCHED = "v2_dispatched"
V2_OUT_FOR_DELIVERY = "v2_out_for_delivery"
V2_DELIVERED = "v2_delivered"
V2_DELAYED = "v2_delayed"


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
    try:
        value = Decimal(amount.strip())
    except (InvalidOperation, AttributeError):
        return _safe(amount)
    if not value.is_finite():
        return _safe(amount)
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
    if is_cod:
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


def awb_for(tracking_number: str | None, tracking_url: str | None) -> str | None:
    if tracking_number and tracking_number.strip():
        return tracking_number.strip()
    if tracking_url:
        try:
            path = urlparse(tracking_url).path
        except ValueError:
            return None
        segments = [seg for seg in path.split("/") if seg]
        if segments:
            return segments[-1]
    return None


def _normalise(params: dict[str, str]) -> dict[str, str]:
    return {key: _safe(val) for key, val in params.items()}

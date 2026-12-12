import pytest

from app.core.notify_guard import (
    FulfillmentNotifyState,
    is_resend,
    is_stale_notification,
    kind_of,
    needs_stale_check,
    should_requeue_inline_timeout,
)

S, D = "fulfillment_shipped", "fulfillment_delivered"
OFD, DLY = "fulfillment_out_for_delivery", "fulfillment_delayed_in_transit"
OC = "order_confirmation"


def _st(status: str | None = None, conf: str | None = None, cancelled: bool = False) -> (
    FulfillmentNotifyState
):
    return FulfillmentNotifyState("gid://shopify/Order/1", cancelled, status, conf)


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("fulfillment_shipped:gid://shopify/Fulfillment/1", S),
        ("order_created:gid://shopify/Order/1", "order_created"),
        ("no-colon", "no-colon"),
    ],
)
def test_kind_of(key: str, kind: str) -> None:
    assert kind_of(key) == kind


@pytest.mark.parametrize(
    ("kind", "code", "retry_count", "expected"),
    [
        (S, "inline_timeout", 0, True),
        (D, "inline_timeout", 0, True),
        (S, "inline_timeout", 1, False),
        (S, "inline_error", 0, False),
        (OC, "inline_timeout", 0, False),
        ("order_created", "inline_timeout", 0, False),
        (OFD, "inline_timeout", 0, False),
        (DLY, "inline_timeout", 0, False),
    ],
)
def test_should_requeue_inline_timeout(
    kind: str, code: str, retry_count: int, expected: bool
) -> None:
    assert should_requeue_inline_timeout(kind, code, retry_count) is expected


@pytest.mark.parametrize(
    ("kind", "retry_count", "stale_check", "resend"),
    [
        (S, 0, False, False),
        (S, 1, True, True),
        (D, 1, True, True),
        (OFD, 0, True, False),
        (DLY, 0, True, False),
        ("order_created", 1, False, False),
    ],
)
def test_needs_stale_check_and_is_resend(
    kind: str, retry_count: int, stale_check: bool, resend: bool
) -> None:
    assert needs_stale_check(kind, retry_count) is stale_check
    assert is_resend(kind, retry_count) is resend


@pytest.mark.parametrize(
    ("kind", "state", "expected"),
    [
        (S, None, False),
        (D, None, False),
        (OFD, None, True),
        (DLY, None, True),
        (S, _st(), False),
        (S, _st("in_transit"), False),
        (S, _st("delivered"), True),
        (S, _st("rto"), True),
        (S, _st("failure"), True),
        (S, _st(conf="pending"), True),
        (S, _st(cancelled=True), True),
        (D, _st("delivered", "sent"), False),
        (D, _st("rto"), True),
        (D, _st(conf="rto"), True),
        (D, _st(cancelled=True), True),
        (OFD, _st("out_for_delivery"), False),
        (OFD, _st("delivered"), True),
        (OFD, _st(conf="pending"), True),
        (DLY, _st("in_transit"), False),
        (DLY, _st("out_for_delivery"), True),
        (DLY, _st("rto"), True),
        (DLY, _st(cancelled=True), True),
        ("order_created", _st(cancelled=True), False),
    ],
)
def test_is_stale_notification(
    kind: str, state: FulfillmentNotifyState | None, expected: bool
) -> None:
    assert is_stale_notification(kind, state) is expected

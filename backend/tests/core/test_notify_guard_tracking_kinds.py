import pytest

from app.core.notify_guard import (
    KIND_IN_CITY,
    KIND_OUT_FOR_DELIVERY,
    KIND_RTO,
    PROACTIVE_KINDS,
    FulfillmentNotifyState,
    is_stale_notification,
    kind_of,
    needs_stale_check,
)


def _state(status: str | None, *, cancelled: bool = False, confirmation: str | None = None):
    return FulfillmentNotifyState("gid://o", cancelled, status, confirmation)


def test_new_kinds_are_proactive_and_stale_checked() -> None:
    assert {KIND_IN_CITY, KIND_RTO} <= PROACTIVE_KINDS
    assert needs_stale_check(KIND_IN_CITY, 0) and needs_stale_check(KIND_RTO, 0)
    assert kind_of(f"{KIND_IN_CITY}:gid://shopify/Fulfillment/1") == KIND_IN_CITY


@pytest.mark.parametrize("status", ["out_for_delivery", "attempted_delivery", "delivered", "rto"])
def test_in_city_is_stale_once_the_parcel_is_past_the_city(status: str) -> None:
    assert is_stale_notification(KIND_IN_CITY, _state(status))


@pytest.mark.parametrize("status", [None, "in_transit", "in_city"])
def test_in_city_is_not_stale_while_in_transit_or_in_city(status: str | None) -> None:
    assert not is_stale_notification(KIND_IN_CITY, _state(status))


def test_in_city_is_stale_when_a_delivery_confirmation_exists() -> None:
    assert is_stale_notification(KIND_IN_CITY, _state("in_city", confirmation="pending"))


def test_rto_is_never_stale_by_status_or_confirmation() -> None:
    assert not is_stale_notification(KIND_RTO, _state("rto", confirmation="rto"))
    assert not is_stale_notification(KIND_RTO, _state("rto"))


@pytest.mark.parametrize("kind", [KIND_IN_CITY, KIND_RTO, KIND_OUT_FOR_DELIVERY])
def test_cancelled_order_is_stale_for_every_proactive_kind(kind: str) -> None:
    assert is_stale_notification(kind, _state("in_transit", cancelled=True))


@pytest.mark.parametrize("kind", [KIND_IN_CITY, KIND_RTO])
def test_unmirrored_fulfillment_drops_the_proactive_message(kind: str) -> None:
    assert is_stale_notification(kind, None)


def test_out_for_delivery_is_not_stale_at_its_own_status() -> None:
    assert not is_stale_notification(KIND_OUT_FOR_DELIVERY, _state("out_for_delivery"))

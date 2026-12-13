import pytest

from app.admin.controls import AdminControls, load_controls, save_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.core.case_handover import hand_over_to_team
from tests.core.harness import PHONE, Harness

OWNER = "+919925491610"
WA_ID = "919999999999"


async def _ctx(h: Harness):
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return await load_whatsapp_config(h.c.config), await load_controls(h.c.config)


async def test_opens_an_other_category_case_and_alerts_the_owner_once(h: Harness) -> None:
    cfg, controls = await _ctx(h)
    assert await hand_over_to_team(h.c, cfg, controls, WA_ID, "en") is True
    cid = await h.c.conversations.get_or_create(PHONE)
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "other" and case.urgency == "normal"
    assert len(h.ops_alerts) == 1 and h.ops_alerts[0][0] == OWNER
    # A second hand-over while the case is open re-uses it and does not page again.
    assert await hand_over_to_team(h.c, cfg, controls, WA_ID, "en") is True
    assert len(h.ops_alerts) == 1
    assert await h.c.cases.get_open(cid) is not None


async def test_case_store_failure_falls_back_to_the_pause_and_a_fallback_alert(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, controls = await _ctx(h)

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(h.c.cases, "open_case", boom)
    assert await hand_over_to_team(h.c, cfg, controls, WA_ID, "en") is False
    cid = await h.c.conversations.get_or_create(PHONE)
    assert await h.c.conversations.get_paused_until(cid) is not None
    assert len(h.ops_alerts) == 1


async def test_never_sends_anything_to_the_customer(h: Harness) -> None:
    cfg, controls = await _ctx(h)
    await hand_over_to_team(h.c, cfg, controls, WA_ID, "en")
    assert h.sent == []


async def test_owner_alert_text_override_is_used_for_a_new_case(h: Harness) -> None:
    cfg, controls = await _ctx(h)
    custom = "Please verify order tavas1 in Shopify admin; outcome UNKNOWN."
    assert await hand_over_to_team(
        h.c, cfg, controls, WA_ID, "en", owner_alert_text=custom
    ) is True
    assert len(h.ops_alerts) == 1
    assert h.ops_alerts[0] == (OWNER, custom)

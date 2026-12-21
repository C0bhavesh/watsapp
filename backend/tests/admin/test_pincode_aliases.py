import logging

import pytest
from fastapi.testclient import TestClient

BASE = "/admin/pincode-aliases"


def login(client: TestClient) -> None:
    r = client.post("/admin/login", json={"password": "test-admin-pass"})
    assert r.status_code == 200, r.text


def _add(client: TestClient, scope: str, key: str, name: str) -> int:
    return client.post(BASE, json={"scope": scope, "key": key, "accepted_name": name}).status_code


def test_all_endpoints_require_auth(client: TestClient) -> None:
    assert client.get(BASE).status_code == 401
    body = {"scope": "pincode", "key": "395007", "accepted_name": "Surat"}
    assert client.post(BASE, json=body).status_code == 401
    assert client.delete(f"{BASE}/1").status_code == 401


def test_add_and_list_round_trip_newest_first(client: TestClient) -> None:
    login(client)
    assert client.get(BASE).json() == {"aliases": []}
    assert _add(client, "pincode", "395007", "Adajan") == 200
    assert _add(client, "pincode", "395009", "Vesu") == 200
    aliases = client.get(BASE).json()["aliases"]
    assert [a["accepted_name"] for a in aliases] == ["Vesu", "Adajan"]
    assert set(aliases[0]) == {"id", "scope", "key", "accepted_name"}
    assert aliases[0]["scope"] == "pincode" and aliases[0]["key"] == "395009"


def test_post_returns_ok(client: TestClient) -> None:
    login(client)
    r = client.post(BASE, json={"scope": "pincode", "key": "395007", "accepted_name": "Adajan"})
    assert r.json() == {"ok": True}


def test_district_key_is_normalised(client: TestClient) -> None:
    login(client)
    assert _add(client, "district", "Surat City", "Surat") == 200
    alias = client.get(BASE).json()["aliases"][0]
    assert alias["scope"] == "district" and alias["key"] == "surat"


@pytest.mark.parametrize(
    "payload",
    [
        {"scope": "pincode", "key": "12345", "accepted_name": "X"},
        {"scope": "pincode", "key": "abcdef", "accepted_name": "X"},
        {"scope": "pincode", "key": "095007", "accepted_name": "X"},
        {"scope": "district", "key": "123 456", "accepted_name": "X"},
        {"scope": "district", "key": "   ", "accepted_name": "X"},
        {"scope": "pincode", "key": "395007", "accepted_name": ""},
        {"scope": "pincode", "key": "395007", "accepted_name": "   "},
        {"scope": "pincode", "key": "395007", "accepted_name": "A" * 81},
        {"scope": "pincode", "key": "395007", "accepted_name": "Sur\x00at"},
        {"scope": "pincode", "key": "395007", "accepted_name": "Sur\nat"},
        {"scope": "pincode", "key": "395007", "accepted_name": "Sur\u200bat"},
        {"scope": "pincode", "key": "395007", "accepted_name": "Sur\u202eat"},
        {"scope": "pincode", "key": "395007", "accepted_name": "1234"},
        {"scope": "pincode", "key": "395007", "accepted_name": "!!!"},
        {"scope": "city", "key": "395007", "accepted_name": "Surat"},
        {"scope": "pincode", "key": "395007"},
        {"scope": "pincode", "key": 395007, "accepted_name": "Surat"},
    ],
)
def test_invalid_input_is_422_and_stores_nothing(
    client: TestClient, payload: dict[str, object]
) -> None:
    login(client)
    assert client.post(BASE, json=payload).status_code == 422
    assert client.get(BASE).json() == {"aliases": []}


def test_accepted_name_is_stripped_and_80_chars_allowed(client: TestClient) -> None:
    login(client)
    assert _add(client, "pincode", "395007", "  " + "a" * 80 + "  ") == 200
    assert client.get(BASE).json()["aliases"][0]["accepted_name"] == "a" * 80


def test_duplicate_add_keeps_one_row(client: TestClient) -> None:
    login(client)
    assert _add(client, "pincode", "395007", "Adajan") == 200
    assert _add(client, "pincode", "395007", "Adajan") == 200
    assert len(client.get(BASE).json()["aliases"]) == 1


def test_delete_then_404(client: TestClient) -> None:
    login(client)
    _add(client, "pincode", "395007", "Adajan")
    alias_id = client.get(BASE).json()["aliases"][0]["id"]
    assert client.delete(f"{BASE}/{alias_id}").json() == {"ok": True}
    assert client.get(BASE).json() == {"aliases": []}
    assert client.delete(f"{BASE}/{alias_id}").status_code == 404


def test_delete_garbage_id_is_422_not_500(client: TestClient) -> None:
    login(client)
    assert client.delete(f"{BASE}/abc").status_code == 422
    assert client.delete(f"{BASE}/99999999999999999999").status_code == 422


def test_writes_are_audited_without_values(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    login(client)
    with caplog.at_level(logging.INFO, logger="app.admin"):
        _add(client, "pincode", "395007", "SecretAdajanName")
        alias_id = client.get(BASE).json()["aliases"][0]["id"]
        client.delete(f"{BASE}/{alias_id}")
    assert "admin_audit action=pincode_alias_add resource=pincode_alias outcome=success" in (
        caplog.text
    )
    assert "admin_audit action=pincode_alias_delete resource=pincode_alias outcome=success" in (
        caplog.text
    )
    assert "SecretAdajanName" not in caplog.text


def test_panel_renders_alias_section_with_textcontent(client: TestClient) -> None:
    assert 'id="alias-table"' in client.get("/admin/ui/").text
    js = client.get("/admin/ui/admin.js").text
    assert "/admin/pincode-aliases" in js

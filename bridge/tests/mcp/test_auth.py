import json

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from milo_common.auth import PairedStore
from milo_bridge.mcp.auth import BearerAuthMiddleware, mint_mcp_token


@pytest.fixture()
def store(tmp_path):
    return PairedStore(tmp_path / "paired.json")


def test_mint_mcp_token_persists_and_returns_hex(store):
    token_hex = mint_mcp_token(store, "laptop-1")
    assert len(token_hex) == 64  # 32 bytes hex-encoded
    assert store.token_for("laptop-1") == bytes.fromhex(token_hex)


def test_mint_mcp_token_refuses_to_overwrite_an_existing_peer(store):
    original_hex = mint_mcp_token(store, "laptop-1")
    with pytest.raises(ValueError):
        mint_mcp_token(store, "laptop-1")
    # The original token must survive the rejected mint attempt.
    assert store.token_for("laptop-1") == bytes.fromhex(original_hex)


def _app_with_auth(store):
    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/ping", ok)])
    return BearerAuthMiddleware(app, store)


def test_missing_headers_are_rejected(store):
    client = TestClient(_app_with_auth(store))
    resp = client.get("/ping")
    assert resp.status_code == 401


def test_unknown_peer_is_rejected(store):
    client = TestClient(_app_with_auth(store))
    resp = client.get("/ping", headers={"Authorization": "Bearer " + "00" * 32, "X-Milo-Peer": "nobody"})
    assert resp.status_code == 401


def test_wrong_token_is_rejected(store):
    mint_mcp_token(store, "laptop-1")
    client = TestClient(_app_with_auth(store))
    resp = client.get("/ping", headers={"Authorization": "Bearer " + "11" * 32, "X-Milo-Peer": "laptop-1"})
    assert resp.status_code == 401


def test_correct_token_is_accepted(store):
    token_hex = mint_mcp_token(store, "laptop-1")
    client = TestClient(_app_with_auth(store))
    resp = client.get("/ping", headers={"Authorization": f"Bearer {token_hex}", "X-Milo-Peer": "laptop-1"})
    assert resp.status_code == 200
    assert resp.text == "ok"


def test_malformed_bearer_token_is_rejected(store):
    mint_mcp_token(store, "laptop-1")
    client = TestClient(_app_with_auth(store))
    resp = client.get("/ping", headers={"Authorization": "Bearer not-hex", "X-Milo-Peer": "laptop-1"})
    assert resp.status_code == 401


def old_method_store(tmp_path) -> PairedStore:
    path = tmp_path / "paired.json"
    path.write_text(json.dumps({"laptop-1": {"token": "22" * 32, "name": "laptop-1", "priority": 0}}))
    return PairedStore(path)


def test_token_from_the_old_method_is_rejected(tmp_path):
    client = TestClient(_app_with_auth(old_method_store(tmp_path)))
    resp = client.get("/ping", headers={"Authorization": "Bearer " + "22" * 32, "X-Milo-Peer": "laptop-1"})
    assert resp.status_code == 401
    assert "paired again" in resp.json()["error"]


def test_a_client_paired_the_old_way_can_be_given_a_new_token(tmp_path):
    store = old_method_store(tmp_path)
    token_hex = mint_mcp_token(store, "laptop-1")
    client = TestClient(_app_with_auth(store))
    resp = client.get("/ping", headers={"Authorization": f"Bearer {token_hex}", "X-Milo-Peer": "laptop-1"})
    assert resp.status_code == 200

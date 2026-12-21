"""`/connectors`: status codes, who may finish a consent, and the MCP relay."""

from __future__ import annotations

import httpx
import pytest
import respx
from cryptography.fernet import Fernet

from src.services import connector_service as c

pytestmark = pytest.mark.anyio

HOME = "https://kwami.test"
KIWI = c.CATALOGUE["kiwi"].url


@pytest.fixture(autouse=True)
def connectors_on(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(c.settings, "google_token_key", key, raising=False)
    monkeypatch.setattr(c.settings, "google_redirect_base_url", None, raising=False)
    monkeypatch.setattr(c.settings, "app_public_url", "https://api.test", raising=False)
    monkeypatch.setattr(c.settings, "cors_origins_str", HOME, raising=False)


def state_of(user_id: str) -> str:
    import json

    data = {"u": user_id, "c": "notion", "r": f"{HOME}/", "v": "v", "i": "https://a.test", "g": {}}
    return c._fernet().encrypt(json.dumps(data).encode()).decode()


async def switch_on(client, connector="kiwi"):
    return await client.post(f"/connectors/{connector}/connect", headers={"Origin": HOME})


async def test_the_whole_life_of_a_connection(tenant_client):
    r = await switch_on(tenant_client)
    assert (r.status_code, r.json()) == (200, {"url": None})
    listed = (await tenant_client.get("/connectors")).json()
    assert listed["enabled"] is True
    assert [x["id"] for x in listed["connectors"] if x["connected"]] == ["kiwi"]
    assert (await tenant_client.delete("/connectors/kiwi")).json() == {"ok": True}
    assert (await tenant_client.delete("/connectors/kiwi")).status_code == 404


async def test_a_page_that_is_not_the_app_cannot_receive_a_connection(tenant_client):
    r = await tenant_client.post("/connectors/kiwi/connect", headers={"Origin": "https://evil"})
    assert r.status_code == 400


async def test_a_service_outside_the_catalogue_is_a_404(tenant_client):
    assert (await switch_on(tenant_client, "nope")).status_code == 404
    assert (await tenant_client.post("/connectors/nope/mcp", json={})).status_code == 404


async def test_an_unconfigured_deployment_is_a_503(tenant_client, monkeypatch):
    monkeypatch.setattr(c.settings, "google_token_key", None, raising=False)
    assert (await switch_on(tenant_client)).status_code == 503


async def test_the_callback_hands_the_code_to_the_app_and_connects_nothing(
    tenant_client, tenant, fake_supabase
):
    state = state_of(tenant.user_id)
    r = await tenant_client.get("/connectors/callback", params={"state": state, "code": "k"})
    assert r.status_code == 302
    fragment = httpx.QueryParams(r.headers["location"].split("#")[1])
    assert r.headers["location"].startswith(f"{HOME}/#")
    assert (fragment["connect"], fragment["grant"]) == ("connector", "k")
    assert not fake_supabase.db.rows("kwami_connectors")


@pytest.mark.parametrize(
    "params", [{}, {"state": "forged", "code": "k"}, {"code": "k", "iss": "https://evil.test"}]
)
async def test_a_consent_not_given_or_not_ours_is_a_page_that_says_so(
    tenant_client, tenant, params
):
    r = await tenant_client.get(
        "/connectors/callback", params={"state": state_of(tenant.user_id), **params}
    )
    assert r.status_code == 400
    assert "Not connected" in r.text


async def test_finishing_answers_for_each_way_it_can_go(tenant_client, tenant, monkeypatch):
    async def tokens(grant, _payload):
        return {**grant, "access_token": "a"}

    monkeypatch.setattr(c, "_ask_for_tokens", tokens)
    body = {"state": state_of(tenant.user_id), "code": "k"}
    r = await tenant_client.post("/connectors/complete", json=body)
    assert r.json() == {"connector": "notion"}
    body = {"state": state_of("someone-else"), "code": "k"}
    assert (await tenant_client.post("/connectors/complete", json=body)).status_code == 403
    body = {"state": "forged", "code": "k"}
    assert (await tenant_client.post("/connectors/complete", json=body)).status_code == 400


async def test_a_call_goes_through_with_its_session(tenant_client):
    await switch_on(tenant_client)
    with respx.mock:
        respx.post(KIWI).respond(
            text="data: {}\n\n",
            headers={"Content-Type": "text/event-stream", "Mcp-Session-Id": "s1"},
        )
        r = await tenant_client.post("/connectors/kiwi/mcp", json={}, headers={"Origin": HOME})
    assert (r.status_code, r.text) == (200, "data: {}\n\n")
    assert r.headers["mcp-session-id"] == "s1"
    assert r.headers["content-type"].startswith("text/event-stream")


@pytest.mark.parametrize(("theirs", "ours"), [(404, 404), (500, 502), (302, 502), (403, 502)])
async def test_what_the_service_says_about_an_error_stays_here(tenant_client, theirs, ours):
    await switch_on(tenant_client)
    with respx.mock:
        respx.post(KIWI).respond(theirs, text="internal secret")
        r = await tenant_client.post("/connectors/kiwi/mcp", json={})
    assert r.status_code == ours
    assert "secret" not in r.text


async def test_calling_what_is_not_connected_or_not_there(tenant_client):
    assert (await tenant_client.post("/connectors/notion/mcp", json={})).status_code == 409
    await switch_on(tenant_client)
    with respx.mock:
        respx.post(KIWI).mock(side_effect=httpx.ConnectError("down"))
        assert (await tenant_client.post("/connectors/kiwi/mcp", json={})).status_code == 502


async def test_a_stranger_gets_nothing(client):
    assert (await client.get("/connectors")).status_code == 401
    assert (await client.post("/connectors/kiwi/mcp", json={})).status_code == 401


async def test_the_browser_may_read_the_session(client):
    r = await client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert "Mcp-Session-Id" in r.headers.get("access-control-expose-headers", "")

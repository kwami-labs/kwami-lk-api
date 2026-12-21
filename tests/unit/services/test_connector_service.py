"""Signing in to an outside service, keeping its tokens, and passing calls on to it."""

from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from cryptography.fernet import Fernet

from src.services import connector_service as c
from src.services import google_service

pytestmark = pytest.mark.anyio

KEY = Fernet.generate_key().decode()
USER = "user-1"
HOME = "https://kwami.test/"
NOTION = c.CATALOGUE["notion"].url
ORIGIN = "https://mcp.notion.com"
AUTHORITY = "https://auth.notion.test"
TOKEN = f"{AUTHORITY}/token"
REGISTER = f"{AUTHORITY}/register"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(c.settings, "google_token_key", KEY, raising=False)
    monkeypatch.setattr(c.settings, "google_redirect_base_url", None, raising=False)
    monkeypatch.setattr(c.settings, "app_public_url", "https://api.test/", raising=False)


@pytest.fixture
def web():
    with respx.mock(assert_all_called=False) as router:
        yield router


def serve_sign_in(web, *, registered: dict | None = None, **authority):
    """A service that says how to sign in, as the MCP authorization spec asks."""
    web.post(NOTION).respond(
        401,
        headers={"WWW-Authenticate": f'Bearer resource_metadata="{ORIGIN}/meta"'},
    )
    web.get(f"{ORIGIN}/meta").respond(
        json={
            "resource": NOTION,
            "authorization_servers": [AUTHORITY],
            "scopes_supported": ["read", "write"],
        }
    )
    web.get(f"{AUTHORITY}/.well-known/oauth-authorization-server").respond(
        json={
            "issuer": AUTHORITY,
            "authorization_endpoint": f"{AUTHORITY}/authorize?theme=dark",
            "token_endpoint": TOKEN,
            "registration_endpoint": REGISTER,
            "token_endpoint_auth_methods_supported": ["none"],
            **authority,
        }
    )
    return web.post(REGISTER).respond(201, json=registered or {"client_id": "client-1"})


def form(route) -> dict[str, str]:
    body = route.calls.last.request.content.decode()
    return {key: values[0] for key, values in parse_qs(body).items()}


async def link(**grant) -> None:
    await c._store(
        USER,
        "notion",
        {
            "client_id": "client-1",
            "client_secret": None,
            "auth_method": "none",
            "token_endpoint": TOKEN,
            "resource": NOTION,
            "access_token": "old",
            "refresh_token": "refresh-1",
            "expires_at": None,
            **grant,
        },
    )


async def consent(web, **authority) -> httpx.QueryParams:
    serve_sign_in(web, **authority)
    return httpx.URL(await c.start(USER, "notion", HOME)).params


class TestSigningIn:
    async def test_the_page_it_opens_carries_all_the_service_needs(self, web):
        register = serve_sign_in(web, scopes_supported=["read", "offline_access"])
        url = httpx.URL(await c.start(USER, "notion", HOME))
        assert str(url).startswith(f"{AUTHORITY}/authorize?")
        assert url.params["theme"] == "dark"
        assert url.params["client_id"] == "client-1"
        assert url.params["redirect_uri"] == "https://api.test/connectors/callback"
        assert url.params["code_challenge_method"] == "S256"
        assert url.params["resource"] == NOTION
        assert url.params["scope"] == "read write offline_access"
        sent = json.loads(register.calls.last.request.content)
        assert sent["redirect_uris"] == ["https://api.test/connectors/callback"]
        assert sent["token_endpoint_auth_method"] == "none"

    async def test_a_local_api_is_returned_to_where_it_is(self, monkeypatch):
        monkeypatch.setattr(c.settings, "google_redirect_base_url", "http://localhost:8080")
        assert c.redirect_uri() == "http://localhost:8080/connectors/callback"

    async def test_the_code_becomes_tokens_nobody_can_read_in_the_database(
        self, web, fake_supabase
    ):
        asked = await consent(web)
        token = web.post(TOKEN).respond(
            json={"access_token": "secret-a", "refresh_token": "secret-r", "expires_in": 3600}
        )
        assert await c.complete(USER, asked["state"], "the-code") == "notion"
        sent = form(token)
        assert sent["code"] == "the-code"
        assert sent["client_id"] == "client-1"
        assert sent["resource"] == NOTION
        assert len(sent["code_verifier"]) >= 43
        assert "client_secret" not in sent
        row = fake_supabase.db.rows("kwami_connectors")[0]
        assert "secret" not in json.dumps(row, default=str)
        assert await c._access_token(USER, "notion") == "secret-a"

    async def test_connecting_again_mends_a_broken_link(self, web, fake_supabase):
        await link()
        await c._needs_reconnect(USER, "notion")
        asked = await consent(web)
        web.post(TOKEN).respond(json={"access_token": "a"})
        await c.complete(USER, asked["state"], "code")
        (row,) = fake_supabase.db.rows("kwami_connectors")
        assert row["needs_reconnect_at"] is None

    @pytest.mark.parametrize(
        ("methods", "in_header"), [(["client_secret_basic"], True), (["client_secret_post"], False)]
    )
    async def test_a_service_that_gives_a_secret_gets_it_back_its_own_way(
        self, web, fake_supabase, methods, in_header
    ):
        serve_sign_in(
            web,
            registered={"client_id": "client-1", "client_secret": "s3"},
            token_endpoint_auth_methods_supported=methods,
        )
        asked = httpx.URL(await c.start(USER, "notion", HOME)).params
        token = web.post(TOKEN).respond(json={"access_token": "a"})
        await c.complete(USER, asked["state"], "code")
        assert ("authorization" in token.calls.last.request.headers) is in_header
        assert (form(token).get("client_secret") == "s3") is not in_header

    async def test_someone_elses_consent_is_not_finished(self, web, fake_supabase):
        asked = await consent(web)
        with pytest.raises(c.WrongUserError):
            await c.complete("user-2", asked["state"], "code")
        assert not fake_supabase.db.rows("kwami_connectors")

    async def test_an_answer_from_another_service_is_refused(self, web):
        state = (await consent(web))["state"]
        assert c.return_target(state) == HOME
        assert c.return_target(state, AUTHORITY) == HOME
        with pytest.raises(c.InvalidConsentError, match="another service"):
            c.return_target(state, "https://evil.test")

    async def test_a_state_made_for_google_is_not_accepted_here(self, monkeypatch):
        monkeypatch.setattr(c.settings, "google_oauth_client_id", "id", raising=False)
        monkeypatch.setattr(c.settings, "google_oauth_client_secret", "x", raising=False)
        state = httpx.URL(google_service.authorization_url(USER, HOME)).params["state"]
        with pytest.raises(c.InvalidConsentError):
            c.return_target(state)

    async def test_a_service_open_to_anybody_is_just_switched_on(self, fake_supabase):
        assert await c.start(USER, "kiwi", HOME) is None
        listed = await c.list_connectors(USER)
        assert [x["id"] for x in listed["connectors"] if x["connected"]] == ["kiwi"]


class TestAServiceThatMisbehaves:
    async def test_it_says_nothing_about_signing_in(self, web):
        web.route().mock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(c.ConnectorUnavailableError, match="how to sign in"):
            await c.start(USER, "notion", HOME)

    async def test_its_metadata_is_not_an_object(self, web):
        web.post(NOTION).respond(401)
        web.get().respond(json=["not", "an", "object"])
        with pytest.raises(c.ConnectorUnavailableError):
            await c.start(USER, "notion", HOME)

    @pytest.mark.parametrize(
        "endpoint", ["authorization_endpoint", "token_endpoint", "registration_endpoint"]
    )
    async def test_an_endpoint_that_is_not_https_is_refused(self, web, endpoint):
        serve_sign_in(web, **{endpoint: "javascript:alert(1)"})
        with pytest.raises(c.ConnectorUnavailableError):
            await c.start(USER, "notion", HOME)

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(500),
            httpx.Response(201, json={"no": "client"}),
            httpx.Response(201, text="<html>"),
        ],
    )
    async def test_it_does_not_register_the_app(self, web, answer):
        serve_sign_in(web)
        web.post(REGISTER).mock(return_value=answer)
        with pytest.raises(c.ConnectorUnavailableError, match="register"):
            await c.start(USER, "notion", HOME)

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            (httpx.Response(400, json={"error": "invalid_grant"}), c.InvalidConsentError),
            (httpx.Response(200, json={"error": "nope"}), c.InvalidConsentError),
            (httpx.Response(503), c.ConnectorUnavailableError),
            (httpx.Response(200, text="<html>"), c.ConnectorUnavailableError),
            (httpx.ConnectError("down"), c.ConnectorUnavailableError),
        ],
    )
    async def test_it_gives_no_token(self, web, fake_supabase, answer, error):
        state = (await consent(web))["state"]
        web.post(TOKEN).mock(side_effect=[answer])
        with pytest.raises(error):
            await c.complete(USER, state, "code")
        assert not fake_supabase.db.rows("kwami_connectors")


class TestConfiguration:
    async def test_without_a_key_nothing_is_offered(self, monkeypatch):
        monkeypatch.setattr(c.settings, "google_token_key", None, raising=False)
        assert (await c.list_connectors(USER))["enabled"] is False
        with pytest.raises(c.ConnectorsNotConfiguredError):
            await c.start(USER, "notion", HOME)

    async def test_only_the_catalogue_can_be_reached(self):
        with pytest.raises(c.UnknownConnectorError):
            await c.start(USER, "https://169.254.169.254/", HOME)
        with pytest.raises(c.UnknownConnectorError):
            await c.relay(USER, "localhost", b"{}", {})
        assert all(service.url.startswith("https://") for service in c.CATALOGUE.values())


class TestTokens:
    async def test_one_that_lasts_is_used_as_it_is(self, fake_supabase):
        await link(expires_at=time.time() + 3600)
        assert await c._access_token(USER, "notion") == "old"

    async def test_one_about_to_expire_is_renewed_and_kept(self, web, fake_supabase):
        await link(expires_at=time.time() + 5)
        token = web.post(TOKEN).respond(json={"access_token": "new", "expires_in": 3600})
        assert await c._access_token(USER, "notion") == "new"
        assert form(token)["refresh_token"] == "refresh-1"
        # No new refresh token came, so the old one is still the one to use.
        assert (await c._grant(USER, "notion"))["refresh_token"] == "refresh-1"

    async def test_calls_at_once_spend_the_refresh_token_once(self, web, fake_supabase):
        await link(expires_at=1)
        token = web.post(TOKEN).respond(json={"access_token": "new", "expires_in": 3600})
        got = await asyncio.gather(*(c._access_token(USER, "notion") for _ in range(3)))
        assert got == ["new"] * 3
        assert token.call_count == 1

    async def test_another_worker_that_renewed_first_is_believed(self, web, fake_supabase):
        await link(expires_at=1)

        async def spent(_request):
            await link(access_token="theirs", expires_at=time.time() + 3600)  # noqa: S106
            return httpx.Response(400)

        web.post(TOKEN).mock(side_effect=spent)
        assert await c._access_token(USER, "notion") == "theirs"

    @pytest.mark.parametrize("refresh_token", ["refresh-1", None])
    async def test_a_link_the_service_ended_asks_to_be_connected_again(
        self, web, fake_supabase, refresh_token
    ):
        await link(expires_at=1, refresh_token=refresh_token)
        web.post(TOKEN).respond(400)
        with pytest.raises(c.NotConnectedError):
            await c._access_token(USER, "notion")
        listed = {x["id"]: x for x in (await c.list_connectors(USER))["connectors"]}
        assert listed["notion"]["needs_reconnect"] is True

    async def test_a_service_that_is_down_does_not_break_the_link(self, web, fake_supabase):
        await link(expires_at=1)
        web.post(TOKEN).respond(503)
        with pytest.raises(c.ConnectorUnavailableError):
            await c._access_token(USER, "notion")
        assert fake_supabase.db.rows("kwami_connectors")[0]["needs_reconnect_at"] is None

    async def test_a_link_kept_under_another_key_is_not_connected(self, monkeypatch, fake_supabase):
        await link()
        monkeypatch.setattr(c.settings, "google_token_key", Fernet.generate_key().decode())
        with pytest.raises(c.NotConnectedError):
            await c._access_token(USER, "notion")


async def read(answer: c.Relay) -> bytes:
    return b"".join([chunk async for chunk in answer.chunks()])


class TestPassingCallsOn:
    async def test_the_service_gets_the_token_and_nothing_of_kwamis(self, web, fake_supabase):
        await link()
        call = web.post(NOTION).respond(
            json={"ok": 1}, headers={"Mcp-Session-Id": "s1", "Set-Cookie": "x=1"}
        )
        answer = await c.relay(
            USER,
            "notion",
            b'{"id":1}',
            {
                "accept": "application/json",
                "mcp-session-id": "s1",
                "authorization": "Bearer kwami-jwt",
                "cookie": "kwami=1",
            },
        )
        assert json.loads(await read(answer)) == {"ok": 1}
        assert answer.headers == {"content-type": "application/json", "mcp-session-id": "s1"}
        sent = call.calls.last.request
        assert sent.content == b'{"id":1}'
        assert sent.headers["authorization"] == "Bearer old"
        assert sent.headers["mcp-session-id"] == "s1"
        assert "cookie" not in sent.headers

    async def test_a_token_turned_away_is_renewed_and_the_call_repeated(self, web, fake_supabase):
        await link()
        web.post(TOKEN).respond(json={"access_token": "new"})
        call = web.post(NOTION).mock(side_effect=[httpx.Response(401), httpx.Response(200)])
        answer = await c.relay(USER, "notion", b"{}", {})
        await read(answer)
        assert [r.request.headers["authorization"] for r in call.calls] == [
            "Bearer old",
            "Bearer new",
        ]

    async def test_a_new_token_turned_away_too_ends_the_link(self, web, fake_supabase):
        await link()
        web.post(TOKEN).respond(json={"access_token": "new"})
        web.post(NOTION).respond(401)
        with pytest.raises(c.NotConnectedError):
            await c.relay(USER, "notion", b"{}", {})
        assert fake_supabase.db.rows("kwami_connectors")[0]["needs_reconnect_at"]

    async def test_an_open_service_gets_no_token_and_only_once_switched_on(
        self, web, fake_supabase
    ):
        call = web.post(c.CATALOGUE["kiwi"].url).respond(json={})
        with pytest.raises(c.NotConnectedError):
            await c.relay(USER, "kiwi", b"{}", {})
        await c.start(USER, "kiwi", HOME)
        await read(await c.relay(USER, "kiwi", b"{}", {}))
        assert "authorization" not in call.calls.last.request.headers

    async def test_a_service_that_does_not_answer(self, web, fake_supabase):
        await link()
        web.post(NOTION).mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(c.ConnectorUnavailableError):
            await c.relay(USER, "notion", b"{}", {})

    async def test_a_stream_is_not_held_open_for_ever(self, web, fake_supabase, monkeypatch):
        await link()
        monkeypatch.setattr(c, "MAX_STREAM_SECONDS", -1)

        class Endless(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    yield b": ping\n\n"

        web.post(NOTION).mock(return_value=httpx.Response(200, stream=Endless()))
        assert await read(await c.relay(USER, "notion", b"{}", {})) == b": ping\n\n"

    async def test_a_stream_cut_short_ends_instead_of_raising(self, web, fake_supabase):
        await link()

        class Cut(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: 1\n\n"
                raise httpx.ReadError("gone")

        web.post(NOTION).mock(return_value=httpx.Response(200, stream=Cut()))
        assert await read(await c.relay(USER, "notion", b"{}", {})) == b"data: 1\n\n"

    async def test_disconnecting_touches_only_that_user(self, fake_supabase):
        await link()
        assert await c.disconnect("user-2", "notion") is False
        assert await c.disconnect(USER, "notion") is True
        assert not fake_supabase.db.rows("kwami_connectors")

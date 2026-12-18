"""LinkedIn and Instagram: signing in, staying signed in, and what can be done there."""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from cryptography.fernet import Fernet

from src.services import connector_service as c
from src.services import social_service as s

pytestmark = pytest.mark.anyio

USER = "user-1"
HOME = "https://kwami.test/"
IG = s.INSTAGRAM
DAY = 24 * 3600


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    key = Fernet.generate_key().decode()
    for name, value in {
        "google_token_key": key,
        "google_redirect_base_url": None,
        "app_public_url": "https://api.test/",
        "linkedin_client_id": "li-id",
        "linkedin_client_secret": "li-secret",
        "instagram_app_id": "ig-id",
        "instagram_app_secret": "ig-secret",
    }.items():
        monkeypatch.setattr(c.settings, name, value, raising=False)
    monkeypatch.setattr(s, "PHOTO_WAIT_SECONDS", 0)


@pytest.fixture
def web():
    with respx.mock(assert_all_called=False) as router:
        yield router


async def link(service: str, **grant) -> None:
    await c._store(USER, service, {"access_token": "tok", "expires_at": None, **grant})


async def say(service: str, message: dict) -> dict:
    answer = await c.relay(USER, service, json.dumps({"id": 1, **message}).encode(), {})
    return json.loads(b"".join([chunk async for chunk in answer.chunks()]))


async def use(service: str, tool: str, **arguments) -> object:
    """What the tool gave, or the text of its error."""
    result = (
        await say(
            service, {"method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        )
    )["result"]
    text = result["content"][0]["text"]
    return text if result["isError"] else json.loads(text)


def sent(route) -> dict:
    return json.loads(route.calls.last.request.content)


async def consent(service: str) -> dict[str, str]:
    url = urlsplit(await c.start(USER, service, HOME))
    return {
        "page": f"{url.netloc}{url.path}",
        **{k: v[0] for k, v in parse_qs(url.query).items()},
    }


class TestBeingOffered:
    async def test_only_with_an_app_of_ours(self, monkeypatch, fake_supabase):
        listed = {x["id"]: x for x in (await c.list_connectors(USER))["connectors"]}
        assert listed["linkedin"]["category"] == "social"
        monkeypatch.setattr(c.settings, "linkedin_client_secret", None)
        ids = [x["id"] for x in (await c.list_connectors(USER))["connectors"]]
        assert "linkedin" not in ids
        assert "instagram" in ids
        with pytest.raises(c.UnknownConnectorError):
            await c.start(USER, "linkedin", HOME)


class TestSigningIn:
    async def test_linkedin(self, web, fake_supabase):
        asked = await consent("linkedin")
        assert asked["page"] == "www.linkedin.com/oauth/v2/authorization"
        assert asked["client_id"] == "li-id"
        assert asked["scope"] == "openid profile w_member_social"
        assert asked["redirect_uri"] == "https://api.test/connectors/callback"
        assert "li-secret" not in json.dumps(asked)
        assert c.return_target(asked["state"]) == HOME

        token = web.post("https://www.linkedin.com/oauth/v2/accessToken").respond(
            json={"access_token": "new", "expires_in": 60 * DAY, "refresh_token": "partners"}
        )
        assert await c.complete(USER, asked["state"], "the-code") == "linkedin"
        form = {k: v[0] for k, v in parse_qs(token.calls.last.request.content.decode()).items()}
        assert (form["code"], form["client_secret"]) == ("the-code", "li-secret")
        kept = await c._grant(USER, "linkedin")
        assert kept["access_token"] == "new"
        assert kept["refresh_token"] is None
        assert "li-secret" not in json.dumps(kept)

    async def test_linkedin_ends_after_its_sixty_days(self, fake_supabase):
        await link("linkedin", expires_at=1)
        with pytest.raises(c.NotConnectedError):
            await say("linkedin", {"method": "ping"})

    @pytest.mark.parametrize("wrapped", [True, False])
    async def test_instagram_swaps_the_short_token_for_the_long_one(
        self, web, fake_supabase, wrapped
    ):
        asked = await consent("instagram")
        assert asked["page"] == "www.instagram.com/oauth/authorize"
        brief = {"access_token": "brief", "user_id": "7"}
        web.post("https://api.instagram.com/oauth/access_token").respond(
            json={"data": [brief]} if wrapped else brief
        )
        long = web.get("https://graph.instagram.com/access_token").respond(
            json={"access_token": "long", "expires_in": 60 * DAY}
        )
        assert await c.complete(USER, asked["state"], "the-code") == "instagram"
        assert long.calls.last.request.url.params["access_token"] == "brief"
        kept = await c._grant(USER, "instagram")
        assert kept["access_token"] == "long"
        # Ten days early: a token here can only be renewed while it is alive.
        assert kept["expires_at"] == pytest.approx(time.time() + 50 * DAY, abs=60)

    async def test_instagram_renews_itself(self, web, fake_supabase):
        await link("instagram", expires_at=1, refresh_token="tok")  # noqa: S106
        renew = web.get("https://graph.instagram.com/refresh_access_token").respond(
            json={"access_token": "next", "expires_in": 60 * DAY}
        )
        assert await c._access_token(USER, "instagram") == "next"
        assert renew.calls.last.request.url.params["access_token"] == "tok"
        assert (await c._grant(USER, "instagram"))["refresh_token"] == "next"

    async def test_a_refused_code_connects_nothing(self, web, fake_supabase):
        asked = await consent("instagram")
        web.post("https://api.instagram.com/oauth/access_token").respond(400)
        with pytest.raises(c.InvalidConsentError):
            await c.complete(USER, asked["state"], "used")
        assert not fake_supabase.db.rows("kwami_connectors")


class TestSpeakingMcp:
    async def test_the_start_of_a_session(self, fake_supabase):
        await link("linkedin")
        hello = await say(
            "linkedin", {"method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        )
        assert hello["result"]["protocolVersion"] == "2025-06-18"
        assert (await say("linkedin", {"method": "ping"}))["result"] == {}
        assert (await say("linkedin", {"method": "prompts/list"}))["error"]["code"] == -32601

    async def test_what_others_will_see_is_marked_so_the_app_asks(self, fake_supabase):
        for service in s.SERVICES:
            await link(service)
            tools = (await say(service, {"method": "tools/list"}))["result"]["tools"]
            for tool in tools:
                reads = tool["name"].startswith(("get_", "list_", "read_"))
                assert tool["annotations"] == {
                    "readOnlyHint": reads,
                    "destructiveHint": not reads,
                }
                assert set(tool["inputSchema"]["required"]) <= set(
                    tool["inputSchema"]["properties"]
                )

    @pytest.mark.parametrize(
        ("body", "status"),
        [(b'{"method":"notifications/initialized"}', 202), (b"nonsense", 400), (b"[]", 400)],
    )
    async def test_messages_with_no_answer(self, body, status):
        assert (await s.respond(s.LINKEDIN, "tok", body)).status_code == status

    async def test_a_tool_that_is_not_there_or_lacks_something(self, fake_supabase):
        await link("linkedin")
        assert await use("linkedin", "nope") == "There is no such tool."
        assert await use("linkedin", "publish_post", text=" ") == "Missing: text"


class TestLinkedIn:
    @pytest.fixture(autouse=True)
    async def linked(self, web, fake_supabase):
        await link("linkedin")
        web.get("https://api.linkedin.com/v2/userinfo").respond(json={"sub": "a1", "name": "Ana"})

    async def test_publishing(self, web):
        posts = web.post("https://api.linkedin.com/rest/posts").respond(
            201, headers={"x-restli-id": "urn:li:share:9"}
        )
        out = await use(
            "linkedin", "publish_post", text="Hi (all) #ai", link="https://kwami.io/blog"
        )
        assert out["url"] == "https://www.linkedin.com/feed/update/urn:li:share:9"
        body = sent(posts)
        assert body["author"] == "urn:li:person:a1"
        assert body["commentary"] == r"Hi \(all\) #ai"
        assert body["content"]["article"] == {
            "source": "https://kwami.io/blog",
            "title": "kwami.io",
        }
        await use("linkedin", "publish_post", text="Just this")
        assert "content" not in sent(posts)
        headers = posts.calls.last.request.headers
        assert headers["authorization"] == "Bearer tok"
        assert headers["linkedin-version"] == s.LINKEDIN_VERSION

    async def test_a_link_that_is_not_one_publishes_nothing(self, web):
        posts = web.post("https://api.linkedin.com/rest/posts")
        assert "https" in await use("linkedin", "publish_post", text="x", link="javascript:1")
        assert not posts.called

    async def test_deleting(self, web):
        gone = web.delete("https://api.linkedin.com/rest/posts/urn%3Ali%3Ashare%3A9").respond(204)
        assert await use("linkedin", "delete_post", post="urn:li:share:9") == {"deleted": True}
        assert gone.called
        assert "publish_post" in await use("linkedin", "delete_post", post="../me")


class TestInstagram:
    @pytest.fixture(autouse=True)
    async def linked(self, web, fake_supabase):
        await link("instagram")

    async def test_the_account_its_posts_and_their_comments(self, web):
        web.get(f"{IG}/me").respond(json={"data": [{"username": "ana"}]})
        assert await use("instagram", "get_profile") == {"username": "ana"}
        web.get(f"{IG}/me/media").respond(json={"data": [{"id": "5"}]})
        assert await use("instagram", "list_posts") == [{"id": "5"}]
        web.get(f"{IG}/5/comments").respond(json={"data": [{"id": "6", "text": "ole"}]})
        assert await use("instagram", "list_comments", post="5") == [{"id": "6", "text": "ole"}]
        reply = web.post(f"{IG}/6/replies").respond(json={"id": "8"})
        assert await use("instagram", "reply_to_comment", comment="6", text="¡gracias!")
        assert sent(reply) == {"message": "¡gracias!"}
        assert "another tool" in await use("instagram", "list_comments", post="../me")

    async def test_publishing_a_photo_waits_until_it_is_ready(self, web):
        made = web.post(f"{IG}/me/media").respond(json={"id": "77"})
        web.get(f"{IG}/77").mock(
            side_effect=[
                httpx.Response(200, json={"status_code": state})
                for state in ("IN_PROGRESS", "FINISHED")
            ]
        )
        publish = web.post(f"{IG}/me/media_publish").respond(json={"id": "88"})
        out = await use("instagram", "publish_photo", image_url="https://x.test/a.jpg")
        assert out == {"published": True, "post": "88"}
        assert sent(made)["image_url"] == "https://x.test/a.jpg"
        assert sent(publish) == {"creation_id": "77"}

    @pytest.mark.parametrize(("state", "says"), [("ERROR", "JPEG"), ("IN_PROGRESS", "preparing")])
    async def test_a_photo_that_is_never_ready_is_not_published(self, web, state, says):
        web.post(f"{IG}/me/media").respond(json={"id": "77"})
        web.get(f"{IG}/77").respond(json={"status_code": state})
        publish = web.post(f"{IG}/me/media_publish")
        assert says in await use("instagram", "publish_photo", image_url="https://x.test/a.png")
        assert not publish.called

    async def test_reading_and_answering_messages(self, web):
        web.get(f"{IG}/me/conversations").respond(json={"data": [{"id": "c1"}, {"id": "c2"}]})
        web.get(f"{IG}/c1").respond(json={"messages": {"data": [{"id": "m1"}, {"id": "m2"}]}})
        web.get(f"{IG}/c2").respond(json={"id": "c2"})
        first = {"id": "m1", "from": {"id": "42", "username": "leo"}, "message": "hola"}
        web.get(f"{IG}/m1").respond(json=first)
        web.get(f"{IG}/m2").respond(json={"id": "m2"})
        assert await use("instagram", "list_conversations") == [
            {"conversation": "c1", "last_message": first},
            {"conversation": "c2", "last_message": None},
        ]
        assert await use("instagram", "read_conversation", conversation="c1") == [
            first,
            {"id": "m2"},
        ]
        send = web.post(f"{IG}/me/messages").respond(json={"message_id": "m3"})
        assert await use("instagram", "send_message", to="42", text="buenas") == {"sent": True}
        assert sent(send) == {"recipient": {"id": "42"}, "message": {"text": "buenas"}}
        assert "1000" in await use("instagram", "send_message", to="42", text="ñ" * 501)


class TestWhenTheServiceSaysNo:
    @pytest.mark.parametrize(
        ("answer", "says"),
        [
            (httpx.Response(400, json={"error": {"code": 4, "message": "SECRET"}}), "Too many"),
            (httpx.Response(400, json={"error": {"code": 200, "message": "SECRET"}}), "allowed"),
            (httpx.Response(500, text="SECRET"), "refused"),
            (httpx.Response(200, json={"data": [{"no_id": 1}]}), "did not answer"),
        ],
    )
    async def test_its_own_words_stay_here(self, web, fake_supabase, answer, says):
        await link("instagram")
        web.get(f"{IG}/me/conversations").mock(return_value=answer)
        text = await use("instagram", "list_conversations")
        assert says in text
        assert "SECRET" not in text

    async def test_a_dead_token_asks_to_be_connected_again(self, web, fake_supabase):
        await link("instagram")
        web.get(f"{IG}/me").respond(400, json={"error": {"code": 190}})
        with pytest.raises(c.NotConnectedError):
            await use("instagram", "get_profile")
        assert fake_supabase.db.rows("kwami_connectors")[0]["needs_reconnect_at"]

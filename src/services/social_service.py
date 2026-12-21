"""LinkedIn and Instagram, which publish no MCP server: this one answers in their place.

Both want an app of ours, made by hand on their sites. Until its id and secret are in the
settings the service is not offered. The consent and the tokens are kept by
`connector_service`, like everybody else's; here is what differs: where the consent is,
how the code becomes a token, and what can be done with it.

LinkedIn lets any app post as the member who signed in. Reading their feed, their messages
or their network is for approved partners only. Instagram works with professional accounts;
anybody's but the app owner's needs Meta's App Review.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from src.core.config import settings

TIMEOUT_SECONDS = 10.0
#: LinkedIn keeps each version for a year at least: move this before November 2027.
LINKEDIN_VERSION = "202611"
INSTAGRAM = "https://graph.instagram.com/v27.0"
#: A link is renewed this long before it dies, with the token that is about to.
RENEW_SECONDS = 10 * 24 * 3600
PHOTO_CHECKS = 8
PHOTO_WAIT_SECONDS = 2.0

Args = dict[str, str]
#: Asks for tokens: method, url and httpx's own arguments. Gives what came back.
Ask = Callable[..., Awaitable[dict[str, Any]]]


class RefusedError(RuntimeError):
    """The service said no. The text is ours, and the model may read it."""


class _TokenRefusedError(RuntimeError):
    """The token no longer works."""


@dataclass(frozen=True)
class Tool:
    description: str
    run: Callable[[httpx.AsyncClient, Args], Awaitable[Any]]
    required: dict[str, str] = field(default_factory=dict)
    optional: dict[str, str] = field(default_factory=dict)
    #: False for what other people will see: the app asks the user first.
    reads: bool = False

    def describe(self, name: str) -> dict[str, Any]:
        fields = {**self.required, **self.optional}
        return {
            "name": name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": {
                    key: {"type": "string", "description": text} for key, text in fields.items()
                },
                "required": list(self.required),
            },
            "annotations": {"readOnlyHint": self.reads, "destructiveHint": not self.reads},
        }


@dataclass(frozen=True)
class Social:
    name: str
    authorize_url: str
    scope: str
    credentials: Callable[[], tuple[str | None, str | None]]
    exchange: Callable[[Ask, str, str], Awaitable[dict[str, Any]]]
    #: None when the service has no way to renew a link without the user.
    renew: Callable[[Ask, str], Awaitable[dict[str, Any]]] | None
    tools: dict[str, Tool]

    @property
    def configured(self) -> bool:
        return all(self.credentials())

    def consent_url(self, redirect_uri: str, state: str) -> str:
        params = {
            "response_type": "code",
            "client_id": str(self.credentials()[0]),
            "redirect_uri": redirect_uri,
            "scope": self.scope,
            "state": state,
        }
        return str(httpx.URL(self.authorize_url, params=params))


def _checked(response: httpx.Response) -> dict[str, Any]:
    """What the service answered. Its own words about an error stay here."""
    try:
        data = response.json()
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if response.status_code == 401 or code in (102, 190):
        raise _TokenRefusedError
    if response.status_code == 429 or code in (4, 17, 341):
        raise RefusedError("Too many requests for now. Try again later.")
    if response.status_code == 403 or code in (3, 10, *range(200, 300)):
        raise RefusedError("This account, or Kwami's app there, is not allowed to do that.")
    if response.status_code >= 400:
        raise RefusedError("The service refused this. Check what was sent.")
    return data


def _https(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise RefusedError("It has to be a public https address.")
    return url


# --- LinkedIn ----------------------------------------------------------------


_LINKEDIN_HEADERS = {
    "Linkedin-Version": LINKEDIN_VERSION,
    "X-Restli-Protocol-Version": "2.0.0",
}


def _linkedin_text(text: str) -> str:
    """Their format cuts a post short at a bare bracket. `#` is left to make hashtags."""
    return re.sub(r"([|{}@\[\]()<>\\*_~])", r"\\\1", text)


async def _linkedin_profile(http: httpx.AsyncClient, _: Args) -> Any:
    me = _checked(await http.get("https://api.linkedin.com/v2/userinfo"))
    return {"id": me["sub"], "name": me.get("name")}


async def _linkedin_post(http: httpx.AsyncClient, args: Args) -> Any:
    me = await _linkedin_profile(http, {})
    post: dict[str, Any] = {
        "author": f"urn:li:person:{me['id']}",
        "commentary": _linkedin_text(args["text"]),
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    if link := args.get("link"):
        title = args.get("link_title") or urlsplit(_https(link)).netloc
        post["content"] = {"article": {"source": _https(link), "title": title[:399]}}
    response = await http.post(
        "https://api.linkedin.com/rest/posts", json=post, headers=_LINKEDIN_HEADERS
    )
    _checked(response)
    urn = response.headers.get("x-restli-id", "")
    return {"published": True, "post": urn, "url": f"https://www.linkedin.com/feed/update/{urn}"}


async def _linkedin_delete(http: httpx.AsyncClient, args: Args) -> Any:
    if not re.fullmatch(r"urn:li:(share|ugcPost):\d+", args["post"]):
        raise RefusedError("post has to be the id that publish_post gave.")
    url = f"https://api.linkedin.com/rest/posts/{quote(args['post'], safe='')}"
    _checked(await http.delete(url, headers={**_LINKEDIN_HEADERS, "X-RestLi-Method": "DELETE"}))
    return {"deleted": True}


async def _linkedin_tokens(ask: Ask, code: str, redirect_uri: str) -> dict[str, Any]:
    client_id, client_secret = LINKEDIN.credentials()
    tokens = await ask(
        "POST",
        "https://www.linkedin.com/oauth/v2/accessToken",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
        },
    )
    # Only partners may renew a link, so whatever comes with the token is no use.
    return {**tokens, "refresh_token": None}


LINKEDIN = Social(
    name="LinkedIn",
    authorize_url="https://www.linkedin.com/oauth/v2/authorization",
    scope="openid profile w_member_social",
    credentials=lambda: (settings.linkedin_client_id, settings.linkedin_client_secret),
    exchange=_linkedin_tokens,
    renew=None,  # the user signs in again every 60 days
    tools={
        "publish_post": Tool(
            "Publish a post on the user's LinkedIn profile, for everybody to see. "
            "Use the user's own words or a text they agreed to. Hashtags work.",
            _linkedin_post,
            required={"text": "The text of the post"},
            optional={"link": "An https address to show under it", "link_title": "Its title"},
        ),
        "delete_post": Tool(
            "Delete a post that publish_post made.",
            _linkedin_delete,
            required={"post": "The post id publish_post gave"},
        ),
        "get_profile": Tool("Whose LinkedIn account this is.", _linkedin_profile, reads=True),
    },
)


# --- Instagram ---------------------------------------------------------------


def _first(data: dict[str, Any]) -> dict[str, Any]:
    """Some answers come as they are and some as a list of one."""
    rows = data.get("data")
    return rows[0] if isinstance(rows, list) and rows else data


def _path(args: Args, key: str) -> str:
    """An id of theirs, safe to put in an address."""
    if not re.fullmatch(r"[\w=-]{1,400}", args[key]):
        raise RefusedError(f"{key} has to be an id that another tool gave.")
    return f"{INSTAGRAM}/{args[key]}"


async def _instagram_profile(http: httpx.AsyncClient, _: Args) -> Any:
    fields = "user_id,username,name,followers_count,media_count"
    return _first(_checked(await http.get(f"{INSTAGRAM}/me", params={"fields": fields})))


async def _instagram_posts(http: httpx.AsyncClient, _: Args) -> Any:
    fields = "id,caption,media_type,permalink,timestamp,comments_count,like_count"
    params = {"fields": fields, "limit": "10"}
    return _checked(await http.get(f"{INSTAGRAM}/me/media", params=params)).get("data", [])


async def _instagram_comments(http: httpx.AsyncClient, args: Args) -> Any:
    params = {"fields": "id,text,username,timestamp"}
    return _checked(await http.get(f"{_path(args, 'post')}/comments", params=params)).get(
        "data", []
    )


async def _instagram_reply(http: httpx.AsyncClient, args: Args) -> Any:
    url = f"{_path(args, 'comment')}/replies"
    return _checked(await http.post(url, json={"message": args["text"]}))


async def _instagram_photo(http: httpx.AsyncClient, args: Args) -> Any:
    photo = {"image_url": _https(args["image_url"]), "caption": args.get("caption", "")}
    made = _checked(await http.post(f"{INSTAGRAM}/me/media", json=photo))
    container = _path({"photo": str(made.get("id"))}, "photo")
    for _ in range(PHOTO_CHECKS):
        status = _checked(await http.get(container, params={"fields": "status_code"}))
        if status.get("status_code") == "FINISHED":
            done = _checked(
                await http.post(f"{INSTAGRAM}/me/media_publish", json={"creation_id": made["id"]})
            )
            return {"published": True, "post": done.get("id")}
        if status.get("status_code") != "IN_PROGRESS":
            raise RefusedError("Instagram could not use that photo. It has to be a JPEG.")
        await asyncio.sleep(PHOTO_WAIT_SECONDS)
    raise RefusedError("Instagram is still preparing the photo, and it was not published.")


async def _newest(http: httpx.AsyncClient, conversation: str, count: int) -> list[Any]:
    """Their API gives the ids of a conversation's messages, then each one by itself."""
    url = _path({"conversation": conversation}, "conversation")
    found = _checked(await http.get(url, params={"fields": "messages"}))
    ids = [str(m["id"]) for m in (found.get("messages") or {}).get("data", [])[:count]]
    params = {"fields": "id,created_time,from,to,message"}
    answers = await asyncio.gather(
        *(http.get(_path({"message": id_}, "message"), params=params) for id_ in ids)
    )
    return [_checked(answer) for answer in answers]


async def _instagram_conversations(http: httpx.AsyncClient, _: Args) -> Any:
    params = {"platform": "instagram"}
    found = _checked(await http.get(f"{INSTAGRAM}/me/conversations", params=params))
    chats = found.get("data", [])[:8]
    last = await asyncio.gather(*(_newest(http, str(chat["id"]), 1) for chat in chats))
    return [
        {"conversation": chat["id"], "last_message": messages[0] if messages else None}
        for chat, messages in zip(chats, last, strict=True)
    ]


async def _instagram_messages(http: httpx.AsyncClient, args: Args) -> Any:
    return await _newest(http, args["conversation"], 10)


async def _instagram_send(http: httpx.AsyncClient, args: Args) -> Any:
    if len(args["text"].encode()) > 1000:
        raise RefusedError("A message holds 1000 bytes at most. Send it in parts.")
    body = {"recipient": {"id": args["to"]}, "message": {"text": args["text"]}}
    _checked(await http.post(f"{INSTAGRAM}/me/messages", json=body))
    return {"sent": True}


async def _instagram_tokens(ask: Ask, code: str, redirect_uri: str) -> dict[str, Any]:
    client_id, client_secret = INSTAGRAM_LOGIN.credentials()
    brief = await ask(
        "POST",
        "https://api.instagram.com/oauth/access_token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code": code,
        },
    )
    # That one lasts an hour. This one, sixty days.
    return _renewable(
        await ask(
            "GET",
            "https://graph.instagram.com/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": client_secret,
                "access_token": _first(brief).get("access_token"),
            },
        )
    )


async def _instagram_renew(ask: Ask, token: str) -> dict[str, Any]:
    return _renewable(
        await ask(
            "GET",
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": token},
        )
    )


def _renewable(tokens: dict[str, Any]) -> dict[str, Any]:
    """A token here renews itself while it still works, so it is used up early."""
    lasts = float(tokens.get("expires_in") or 0) - RENEW_SECONDS
    return {**tokens, "refresh_token": tokens.get("access_token"), "expires_in": max(lasts, 1)}


INSTAGRAM_LOGIN = Social(
    name="Instagram",
    authorize_url="https://www.instagram.com/oauth/authorize",
    scope=(
        "instagram_business_basic,instagram_business_content_publish,"
        "instagram_business_manage_comments,instagram_business_manage_messages"
    ),
    credentials=lambda: (settings.instagram_app_id, settings.instagram_app_secret),
    exchange=_instagram_tokens,
    renew=_instagram_renew,
    tools={
        "list_conversations": Tool(
            "The user's latest Instagram direct messages: each conversation and its last message.",
            _instagram_conversations,
            reads=True,
        ),
        "read_conversation": Tool(
            "The last ten messages of one Instagram conversation, newest first.",
            _instagram_messages,
            required={"conversation": "The id list_conversations gave"},
            reads=True,
        ),
        "send_message": Tool(
            "Send a direct message on Instagram to somebody who wrote in the last 24 hours. "
            "Instagram refuses it to anybody else.",
            _instagram_send,
            required={"to": "The id in from of a message they sent", "text": "The message"},
        ),
        "list_posts": Tool(
            "The user's last ten Instagram posts, with their likes and comments.",
            _instagram_posts,
            reads=True,
        ),
        "list_comments": Tool(
            "The comments on one of the user's Instagram posts.",
            _instagram_comments,
            required={"post": "The id list_posts gave"},
            reads=True,
        ),
        "reply_to_comment": Tool(
            "Reply in public to a comment on the user's Instagram post.",
            _instagram_reply,
            required={"comment": "The id list_comments gave", "text": "The reply"},
        ),
        "publish_photo": Tool(
            "Publish a photo on the user's Instagram, for everybody to see.",
            _instagram_photo,
            required={"image_url": "The public https address of a JPEG"},
            optional={"caption": "The text under it"},
        ),
        "get_profile": Tool("Whose Instagram account this is.", _instagram_profile, reads=True),
    },
)

SERVICES: dict[str, Social] = {"linkedin": LINKEDIN, "instagram": INSTAGRAM_LOGIN}


# --- Speaking MCP ------------------------------------------------------------


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


async def _call(service: Social, token: str, params: dict[str, Any]) -> dict[str, Any]:
    tool = service.tools.get(str(params.get("name")))
    if tool is None:
        return _text("There is no such tool.", error=True)
    sent = params.get("arguments")
    args = {
        key: str(value).strip()
        for key, value in (sent if isinstance(sent, dict) else {}).items()
        if value is not None and str(value).strip()
    }
    missing = [key for key in tool.required if key not in args]
    if missing:
        return _text(f"Missing: {', '.join(missing)}", error=True)
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT_SECONDS, headers={"Authorization": f"Bearer {token}"}
        ) as http:
            return _text(json.dumps(await tool.run(http, args), ensure_ascii=False))
    except RefusedError as exc:
        return _text(str(exc), error=True)
    except (httpx.HTTPError, KeyError):
        return _text(f"{service.name} did not answer as it should.", error=True)


async def respond(service: Social, token: str, body: bytes) -> httpx.Response:
    """Answer one MCP message as a server of this service would, with a 401 for a dead token."""
    try:
        message = json.loads(body)
    except ValueError:
        message = None
    if not isinstance(message, dict):
        return httpx.Response(400)
    if "id" not in message:
        return httpx.Response(202)
    sent = message.get("params")
    params: dict[str, Any] = sent if isinstance(sent, dict) else {}
    answer: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    match message.get("method"):
        case "initialize":
            answer["result"] = {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": service.name, "version": "1"},
            }
        case "ping":
            answer["result"] = {}
        case "tools/list":
            answer["result"] = {"tools": [t.describe(n) for n, t in service.tools.items()]}
        case "tools/call":
            try:
                answer["result"] = await _call(service, token, params)
            except _TokenRefusedError:
                return httpx.Response(401)
        case _:
            answer["error"] = {"code": -32601, "message": "Method not found"}
    return httpx.Response(200, json=answer)

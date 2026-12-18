"""The outside services a user signs in to from the app, so their kwami can use them.

Each one publishes an MCP server. The app could talk to it directly, but most refuse
a browser's origin, and the tokens would have to live in the page. So the sign-in, the
tokens and the calls go through here: the app speaks MCP to `/connectors/{id}/mcp` and
this module passes it on with the user's token.

LinkedIn and Instagram have no such server: `social_service` answers for them, behind the
same endpoint.

Only the services in `CATALOGUE` can be reached. The address never comes from the
caller, or this would fetch any URL for anybody, from inside the network.

What a service answers is data. Nothing it says about an error is passed on or logged.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import httpx
from cryptography.fernet import Fernet, InvalidToken

from src.core.config import settings
from src.services.channels import now_iso
from src.services.credits import get_supabase_admin
from src.services.social_service import SERVICES as SOCIAL
from src.services.social_service import respond

logger = logging.getLogger("kwami-api")

TABLE = "kwami_connectors"
TIMEOUT_SECONDS = 10.0
#: The app gives up on a tool after 25 s and the agent after 30.
CALL_TIMEOUT_SECONDS = 30.0
#: A server may keep the stream of an answer open for news nobody here wants.
MAX_STREAM_SECONDS = 60.0
STATE_TTL_SECONDS = 600
#: Refreshed this long before it expires, so one never dies in the middle of a call.
EXPIRY_MARGIN_SECONDS = 60
PASSED_ON = ("content-type", "accept", "mcp-session-id", "mcp-protocol-version")
PASSED_BACK = ("content-type", "mcp-session-id")


@dataclass(frozen=True)
class Connector:
    name: str
    url: str
    category: str
    #: False for a service that answers anybody: connecting it only switches it on.
    sign_in: bool = True


# Each was asked how an app may sign its users in on 2026-12-18, and lets one register
# itself. Those that want an app registered by hand first (Slack, Box, GitHub, HubSpot,
# Asana) are not here: they need a client of ours before they can work.
CATALOGUE: dict[str, Connector] = {
    "notion": Connector("Notion", "https://mcp.notion.com/mcp", "notes"),
    "evernote": Connector("Evernote", "https://mcp.evernote.com/mcp", "notes"),
    "granola": Connector("Granola", "https://mcp.granola.ai/mcp", "notes"),
    "fireflies": Connector("Fireflies", "https://api.fireflies.ai/mcp", "notes"),
    "todoist": Connector("Todoist", "https://ai.todoist.net/mcp", "tasks"),
    "ticktick": Connector("TickTick", "https://mcp.ticktick.com", "tasks"),
    "clickup": Connector("ClickUp", "https://mcp.clickup.com/mcp", "tasks"),
    "monday": Connector("monday.com", "https://mcp.monday.com/mcp", "tasks"),
    "linear": Connector("Linear", "https://mcp.linear.app/mcp", "tasks"),
    "atlassian": Connector("Jira & Confluence", "https://mcp.atlassian.com/v1/mcp", "tasks"),
    "calendly": Connector("Calendly", "https://mcp.calendly.com", "tasks"),
    "dropbox": Connector("Dropbox", "https://mcp.dropbox.com/mcp", "files"),
    "airtable": Connector("Airtable", "https://mcp.airtable.com/mcp", "files"),
    "canva": Connector("Canva", "https://mcp.canva.com/mcp", "files"),
    "miro": Connector("Miro", "https://mcp.miro.com/", "files"),
    "strava": Connector("Strava", "https://mcp.strava.com/mcp", "life"),
    "kiwi": Connector("Kiwi.com", "https://mcp.kiwi.com", "life", sign_in=False),
    "trivago": Connector("trivago", "https://mcp.trivago.com/mcp", "life", sign_in=False),
    "paypal": Connector("PayPal", "https://mcp.paypal.com/mcp", "money"),
    "zapier": Connector("Zapier", "https://mcp.zapier.com/api/mcp/mcp", "more"),
}

#: One refresh at a time per link: most services take a refresh token only once.
#: ponytail: per process. Two workers can still race; the loser reads the winner's row.
_refreshing: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


class ConnectorsNotConfiguredError(RuntimeError):
    """The deployment cannot keep tokens, or has no address to come back to."""


class UnknownConnectorError(ValueError):
    """Not in the catalogue."""


class InvalidConsentError(ValueError):
    """The state is forged or stale, or the service refused the code."""


class WrongUserError(InvalidConsentError):
    """The consent was started by someone other than who is finishing it."""


class NotConnectedError(RuntimeError):
    """The user has not connected this, or the service no longer honours the link."""


class ConnectorUnavailableError(RuntimeError):
    """The service did not answer as it should. Carries no upstream text."""


def _base_url() -> str | None:
    # The same two addresses as Google's consent: a local API is not at its public one.
    return settings.google_redirect_base_url or settings.app_public_url


def is_enabled() -> bool:
    return bool(settings.google_token_key and _base_url())


def _fernet() -> Fernet:
    """Its own key, made from the one that keeps Google's tokens.

    So nothing encrypted for one is ever accepted by the other, and a deployment that
    already links Google has nothing more to set.
    """
    if not is_enabled():
        raise ConnectorsNotConfiguredError("GOOGLE_TOKEN_KEY or APP_PUBLIC_URL is not set")
    digest = hashlib.sha256(f"connectors:{settings.google_token_key}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def redirect_uri() -> str:
    return f"{str(_base_url()).rstrip('/')}/connectors/callback"


def _available() -> dict[str, Connector]:
    social = {k: Connector(s.name, "", "social") for k, s in SOCIAL.items() if s.configured}
    return {**social, **CATALOGUE}


def _find(connector: str) -> Connector:
    service = _available().get(connector)
    if service is None:
        raise UnknownConnectorError("Unknown connector")
    return service


async def list_connectors(user_id: str) -> dict[str, Any]:
    """The catalogue and what this user has connected. Works unconfigured: nothing is."""
    enabled = is_enabled()
    rows: dict[str, Any] = {}
    if enabled:
        result = await (
            get_supabase_admin()
            .table(TABLE)
            .select("connector, needs_reconnect_at")
            .eq("user_id", user_id)
            .execute()
        )
        found: list[Any] = result.data or []
        rows = {row["connector"]: row for row in found}
    return {
        "enabled": enabled,
        "connectors": [
            {
                "id": key,
                "name": connector.name,
                "category": connector.category,
                "connected": key in rows,
                "needs_reconnect": bool(rows.get(key, {}).get("needs_reconnect_at")),
            }
            for key, connector in _available().items()
        ],
    }


# --- Signing in --------------------------------------------------------------


async def _get_json(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    try:
        response = await client.get(url, headers={"Accept": "application/json"})
        data = response.json() if response.status_code == 200 else {}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _well_known(base: str, name: str) -> list[str]:
    url = urlsplit(base)
    origin, path = f"{url.scheme}://{url.netloc}", url.path.rstrip("/")
    return list(
        dict.fromkeys([f"{origin}/.well-known/{name}{path}", f"{origin}/.well-known/{name}"])
    )


async def _first_with(client: httpx.AsyncClient, urls: list[str], key: str) -> dict[str, Any]:
    for url in urls:
        data = await _get_json(client, url)
        if key in data:
            return data
    return {}


async def _discover(client: httpx.AsyncClient, url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Who signs in the users of this server: its own metadata, and the authority's."""
    probe = {"jsonrpc": "2.0", "id": 0, "method": "ping"}
    headers = {"Accept": "application/json, text/event-stream"}
    challenge = ""
    try:
        async with client.stream("POST", url, json=probe, headers=headers) as response:
            challenge = response.headers.get("www-authenticate", "")
    except httpx.HTTPError:
        pass  # the well-known addresses may still answer
    hint = re.search(r'resource_metadata="(https://[^"]+)"', challenge)
    resource = await _first_with(
        client,
        ([hint[1]] if hint else []) + _well_known(url, "oauth-protected-resource"),
        "authorization_servers",
    )
    issuer = str((resource.get("authorization_servers") or [url])[0])
    authority = await _first_with(
        client,
        _well_known(issuer, "oauth-authorization-server")
        + _well_known(issuer, "openid-configuration"),
        "token_endpoint",
    )
    for endpoint in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        if not str(authority.get(endpoint, "")).startswith("https://"):
            raise ConnectorUnavailableError("The service does not say how to sign in")
    return resource, authority


async def _register(
    client: httpx.AsyncClient, authority: dict[str, Any], scope: str
) -> dict[str, Any]:
    """Kwami as a client of this service, for this consent alone.

    ponytail: registers on every consent, so there is no shared client to expire or go
    missing. The 2026-07-28 MCP spec prefers a client metadata document; every service
    in the catalogue still registers, so add one when the first stops.
    """
    supported = authority.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    wanted = ("none", "client_secret_post", "client_secret_basic")
    method = next((m for m in wanted if m in supported), "none")
    body = {
        "client_name": "Kwami",
        "redirect_uris": [redirect_uri()],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        **({"scope": scope} if scope else {}),
    }
    try:
        response = await client.post(authority["registration_endpoint"], json=body)
        data = response.json() if response.status_code < 300 else {}
    except (httpx.HTTPError, ValueError) as exc:
        raise ConnectorUnavailableError("The service did not register the app") from exc
    if not isinstance(data, dict) or not data.get("client_id"):
        raise ConnectorUnavailableError("The service did not register the app")
    return {
        "client_id": str(data["client_id"]),
        "client_secret": data.get("client_secret"),
        "auth_method": data.get("token_endpoint_auth_method") or method,
    }


def _scope(resource: dict[str, Any], authority: dict[str, Any]) -> str:
    scopes = [str(s) for s in resource.get("scopes_supported") or []]
    # Without it some services hand out a token that dies in an hour, for good.
    if "offline_access" in (authority.get("scopes_supported") or []):
        scopes.append("offline_access")
    return " ".join(dict.fromkeys(scopes))


async def start(user_id: str, connector: str, target: str) -> str | None:
    """Where to send the user to sign in, or None when there is nothing to sign in to."""
    fernet = _fernet()
    service = _find(connector)
    if not service.sign_in:
        await _store(user_id, connector, {})
        return None
    if own := SOCIAL.get(connector):
        kept = {"u": user_id, "c": connector, "r": target, "i": None}
        return own.consent_url(redirect_uri(), fernet.encrypt(json.dumps(kept).encode()).decode())
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=True) as client:
        resource, authority = await _discover(client, service.url)
        scope = _scope(resource, authority)
        grant = {
            **await _register(client, authority, scope),
            "token_endpoint": authority["token_endpoint"],
            "resource": str(resource.get("resource") or service.url),
        }
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = {
        "u": user_id,
        "c": connector,
        "r": target,
        "v": verifier,
        "i": authority.get("issuer"),
        "g": grant,
    }
    params = {
        "response_type": "code",
        "client_id": grant["client_id"],
        "redirect_uri": redirect_uri(),
        "state": fernet.encrypt(json.dumps(state).encode()).decode(),
        "code_challenge": challenge.rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        "resource": grant["resource"],
        **({"scope": scope} if scope else {}),
    }
    return str(httpx.URL(authority["authorization_endpoint"]).copy_merge_params(params))


def _read_state(state: str) -> dict[str, Any]:
    try:
        data = json.loads(_fernet().decrypt(state.encode(), ttl=STATE_TTL_SECONDS))
    except (InvalidToken, ValueError) as exc:
        raise InvalidConsentError("Invalid or expired state") from exc
    return dict(data)


def return_target(state: str, issuer: str = "") -> str:
    """Where the callback passes the code on to.

    `issuer` is who the answer says it comes from (RFC 9207). One that is not who the
    user was sent to means the code belongs to another service.
    """
    data = _read_state(state)
    if issuer and data["i"] and issuer != data["i"]:
        raise InvalidConsentError("The answer came from another service")
    return str(data["r"])


async def _ask(method: str, url: str, **sent: Any) -> dict[str, Any]:
    """What a token endpoint answers. `InvalidConsentError` if it says no."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.request(
                method, url, headers={"Accept": "application/json"}, **sent
            )
        if response.status_code in (400, 401, 403):
            raise InvalidConsentError("The service refused this")
        tokens = response.json() if response.status_code < 300 else None
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise ConnectorUnavailableError("The service did not answer") from exc
    if tokens is None:
        raise ConnectorUnavailableError("The service did not answer")
    return tokens if isinstance(tokens, dict) else {}


def _with_tokens(grant: dict[str, Any], tokens: dict[str, Any]) -> dict[str, Any]:
    if not tokens.get("access_token"):
        raise InvalidConsentError("The service returned no token")
    lasts = tokens.get("expires_in")
    return {
        **grant,
        "access_token": str(tokens["access_token"]),
        # Kept when no new one comes: then the old one still works.
        "refresh_token": tokens.get("refresh_token") or grant.get("refresh_token"),
        "expires_at": time.time() + float(lasts) if lasts else None,
    }


async def _ask_for_tokens(grant: dict[str, Any], payload: dict[str, str]) -> dict[str, Any]:
    """The grant with fresh tokens."""
    data = {"client_id": grant["client_id"], "resource": grant["resource"], **payload}
    auth = None
    if grant.get("client_secret"):
        if grant["auth_method"] == "client_secret_basic":
            auth = httpx.BasicAuth(grant["client_id"], grant["client_secret"])
        else:
            data["client_secret"] = grant["client_secret"]
    tokens = await _ask(
        "POST", grant["token_endpoint"], data=data, auth=auth or httpx.USE_CLIENT_DEFAULT
    )
    return _with_tokens(grant, tokens)


async def _renew(connector: str, grant: dict[str, Any]) -> dict[str, Any]:
    own = SOCIAL.get(connector)
    if own and own.renew:
        return _with_tokens(grant, await own.renew(_ask, grant["refresh_token"]))
    return await _ask_for_tokens(
        grant, {"grant_type": "refresh_token", "refresh_token": grant["refresh_token"]}
    )


async def complete(user_id: str, state: str, code: str) -> str:
    """Swap the code for tokens, for the signed-in user who started this consent."""
    data = _read_state(state)
    if data["u"] != user_id:
        raise WrongUserError("Another user started this connection")
    if own := SOCIAL.get(data["c"]):
        tokens = await own.exchange(_ask, code, redirect_uri())
        await _store(user_id, data["c"], _with_tokens({}, tokens))
        return str(data["c"])
    grant = await _ask_for_tokens(
        data["g"],
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": data["v"],
            "redirect_uri": redirect_uri(),
        },
    )
    await _store(user_id, data["c"], grant)
    return str(data["c"])


async def _store(user_id: str, connector: str, grant: dict[str, Any]) -> None:
    await (
        get_supabase_admin()
        .table(TABLE)
        .upsert(
            {
                "user_id": user_id,
                "connector": connector,
                "grant_encrypted": _fernet().encrypt(json.dumps(grant).encode()).decode(),
                "needs_reconnect_at": None,
                "updated_at": now_iso(),
            },
            on_conflict="user_id,connector",
        )
        .execute()
    )


async def disconnect(user_id: str, connector: str) -> bool:
    """Forget the tokens. Taking the permission back is done on the service's own site."""
    result = await (
        get_supabase_admin()
        .table(TABLE)
        .delete()
        .eq("user_id", user_id)
        .eq("connector", connector)
        .execute()
    )
    return bool(result.data)


# --- Using it ----------------------------------------------------------------


async def _grant(user_id: str, connector: str) -> dict[str, Any]:
    result = await (
        get_supabase_admin()
        .table(TABLE)
        .select("grant_encrypted")
        .eq("user_id", user_id)
        .eq("connector", connector)
        .limit(1)
        .execute()
    )
    rows: list[Any] = result.data or []
    if not rows:
        raise NotConnectedError("Not connected")
    try:
        return dict(json.loads(_fernet().decrypt(rows[0]["grant_encrypted"].encode())))
    except InvalidToken as exc:
        raise NotConnectedError("The stored link cannot be read") from exc


async def _needs_reconnect(user_id: str, connector: str) -> None:
    await (
        get_supabase_admin()
        .table(TABLE)
        .update({"needs_reconnect_at": now_iso()})
        .eq("user_id", user_id)
        .eq("connector", connector)
        .execute()
    )


async def _access_token(user_id: str, connector: str, refused: str | None = None) -> str:
    """A token that should work. `refused` is one the service has just turned away."""
    lock = _refreshing.setdefault((user_id, connector), asyncio.Lock())
    async with lock:
        grant = await _grant(user_id, connector)
        expires_at = grant.get("expires_at")
        alive = expires_at is None or expires_at > time.time() + EXPIRY_MARGIN_SECONDS
        if alive and grant["access_token"] != refused:
            return str(grant["access_token"])
        if grant.get("refresh_token"):
            try:
                fresh = await _renew(connector, grant)
                await _store(user_id, connector, fresh)
                return str(fresh["access_token"])
            except InvalidConsentError:
                # Another worker may have spent this refresh token a moment ago.
                latest = await _grant(user_id, connector)
                if latest["access_token"] != grant["access_token"]:
                    return str(latest["access_token"])
        await _needs_reconnect(user_id, connector)
        raise NotConnectedError("The service no longer honours this link")


async def _send(url: str, body: bytes, headers: dict[str, str], token: str | None) -> Relay:
    client = httpx.AsyncClient(timeout=CALL_TIMEOUT_SECONDS)
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    request = client.build_request("POST", url, content=body, headers={**headers, **auth})
    try:
        return Relay(client, await client.send(request, stream=True))
    except httpx.HTTPError as exc:
        await client.aclose()
        raise ConnectorUnavailableError("The service did not answer") from exc


@dataclass(frozen=True)
class Relay:
    """An answer on its way back to the app. Whoever holds it must read or close it."""

    client: httpx.AsyncClient
    response: httpx.Response

    @property
    def headers(self) -> dict[str, str]:
        sent = self.response.headers
        return {name: sent[name] for name in PASSED_BACK if name in sent}

    async def close(self) -> None:
        await self.response.aclose()
        await self.client.aclose()

    async def chunks(self) -> AsyncIterator[bytes]:
        deadline = time.monotonic() + MAX_STREAM_SECONDS
        try:
            async for chunk in self.response.aiter_bytes():
                yield chunk
                if time.monotonic() > deadline:
                    break
        except httpx.HTTPError:
            logger.warning("A connector's answer was cut short")
        finally:
            await self.close()


async def relay(user_id: str, connector: str, body: bytes, sent: Mapping[str, str]) -> Relay:
    """Pass one MCP message on to the service, as this user."""
    service = _find(connector)
    headers = {name: sent[name] for name in PASSED_ON if name in sent}
    if not service.sign_in:
        await _grant(user_id, connector)  # switched on by this user, or not
        return await _send(service.url, body, headers, None)
    own = SOCIAL.get(connector)

    async def send(token: str) -> Relay:
        if own:
            return Relay(httpx.AsyncClient(), await respond(own, token, body))
        return await _send(service.url, body, headers, token)

    token = await _access_token(user_id, connector)
    answer = await send(token)
    if answer.response.status_code != 401:
        return answer
    await answer.close()
    token = await _access_token(user_id, connector, refused=token)
    answer = await send(token)
    if answer.response.status_code == 401:
        await answer.close()
        await _needs_reconnect(user_id, connector)
        raise NotConnectedError("The service no longer honours this link")
    return answer

"""The outside services a user connects: signing in to them, and talking to them."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from src.api.deps import require_auth
from src.api.ratelimit import PROVISIONING_LIMIT, limiter
from src.core.security import AuthUser
from src.services import connector_service as connectors
from src.services import oauth_return
from src.services.oauth_return import UnknownReturnError

router = APIRouter()

T = TypeVar("T")

_PAGE = (
    "<!doctype html><html lang=en><meta charset=utf-8><title>Kwami</title>"
    "<body style='font-family:system-ui;text-align:center;padding:4rem;"
    "background:#0b0d12;color:#e8eaf0'>"
    "<h1>Not connected</h1><p>Go back to the app and try again.</p></body></html>"
)


class ConnectRequest(BaseModel):
    desktop: bool = False


class CompleteRequest(BaseModel):
    # The state carries the client the service gave us, which some make very long.
    state: str = Field(..., min_length=1, max_length=16_384)
    code: str = Field(..., min_length=1, max_length=8192)


async def _call(call: Awaitable[T]) -> T:
    try:
        return await call
    except connectors.ConnectorsNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail="Connectors are not configured") from exc
    except connectors.UnknownConnectorError as exc:
        raise HTTPException(status_code=404, detail="Unknown connector") from exc
    except connectors.WrongUserError as exc:
        raise HTTPException(status_code=403, detail="Another user started this") from exc
    except connectors.InvalidConsentError as exc:
        raise HTTPException(status_code=400, detail="The service refused this") from exc
    except connectors.NotConnectedError as exc:
        raise HTTPException(status_code=409, detail="Not connected") from exc
    except connectors.ConnectorUnavailableError as exc:
        raise HTTPException(status_code=502, detail="The service did not answer") from exc


@router.get("")
async def catalogue(user: Annotated[AuthUser, Depends(require_auth)]) -> dict[str, Any]:
    """List the services that can be connected, and which of them this user has.

    Returns `enabled` and `connectors`, each with `id`, `name`, `category`, `connected` and
    `needs_reconnect`.
    Needs the user's JWT.
    """
    return await connectors.list_connectors(user.id)


@router.post("/{connector}/connect")
@limiter.limit(PROVISIONING_LIMIT)
async def connect(
    request: Request,
    connector: str,
    user: Annotated[AuthUser, Depends(require_auth)],
    body: ConnectRequest = ConnectRequest(),  # noqa: B008
) -> dict[str, str | None]:
    """Start connecting a service and return the page where the user signs in to it.

    Returns `{url}`; null means the service needs no sign-in and is connected already.
    Errors: 400 if the return target is unknown, 404 for a service not in the catalogue,
    502 if the service does not answer, 503 if connectors are not configured.
    Needs the user's JWT.
    """
    try:
        target = oauth_return.return_target(request.headers.get("origin"), desktop=body.desktop)
    except UnknownReturnError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"url": await _call(connectors.start(user.id, connector, target))}


@router.get("/callback", response_class=HTMLResponse)
async def callback(
    state: str = Query(default=""), code: str = Query(default=""), iss: str = Query(default="")
) -> Response:
    """Where the service sends the browser. It connects nothing: see `oauth_return`."""
    try:
        if not code:
            raise connectors.InvalidConsentError("Consent not given")
        target = connectors.return_target(state, iss)
    except (connectors.InvalidConsentError, connectors.ConnectorsNotConfiguredError):
        return HTMLResponse(_PAGE, status_code=400)
    return RedirectResponse(oauth_return.return_url(target, "connector", state, code), 302)


@router.post("/complete")
@limiter.limit(PROVISIONING_LIMIT)
async def complete(
    request: Request,
    body: CompleteRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
) -> dict[str, str]:
    """The app, signed in, finishes what the callback passed on. Returns `{connector}`."""
    return {"connector": await _call(connectors.complete(user.id, body.state, body.code))}


@router.post("/{connector}/mcp")
async def mcp(
    request: Request, connector: str, user: Annotated[AuthUser, Depends(require_auth)]
) -> Response:
    """Pass one MCP message (JSON-RPC over Streamable HTTP) on to a connected service.

    Errors: 404 for a service not in the catalogue, or a session the service has ended;
    409 if it is not connected; 502 if it does not answer.
    Needs the user's JWT.
    """
    answer = await _call(
        connectors.relay(user.id, connector, await request.body(), request.headers)
    )
    status = answer.response.status_code
    if status >= 300:
        await answer.close()
        # 404 is how a server says the session is over, and the app starts a new one.
        raise HTTPException(
            status_code=404 if status == 404 else 502, detail="The service refused the request"
        )
    return StreamingResponse(answer.chunks(), status_code=status, headers=answer.headers)


@router.delete("/{connector}")
async def disconnect(
    connector: str, user: Annotated[AuthUser, Depends(require_auth)]
) -> dict[str, bool]:
    """Forget a connected service. Returns `{ok: true}`, or 404 if it was not connected."""
    if not await connectors.disconnect(user.id, connector):
        raise HTTPException(status_code=404, detail="Not connected")
    return {"ok": True}

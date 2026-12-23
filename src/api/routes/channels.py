"""Per-kwami telephony and messaging APIs."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from src.api.deps import require_auth
from src.api.ratelimit import PROVISIONING_LIMIT, limiter
from src.core.config import settings
from src.core.errors import failure_kind
from src.core.security import AuthUser
from src.services.channels import (
    build_agent_bootstrap_payload,
    create_call_event,
    create_message_event,
    delete_kwami_channels,
    ensure_contact,
    ensure_conversation,
    get_channel,
    get_channel_by_kind,
    get_owned_kwami,
    list_channels_for_kwami,
    list_channels_sharing_twilio_incoming,
    normalize_phone_number,
    recent_events_for_kwami,
    update_channel,
    upsert_channel,
)
from src.services.telephony import (
    create_outbound_call,
    remove_phone_from_shared_livekit_trunks,
    sync_shared_livekit_trunks,
)
from src.services.twilio_service import (
    attach_phone_number_to_sip_trunk,
    detach_phone_number_from_sip_trunk,
    extract_twilio_error,
    place_direct_pstn_test_call,
    purchase_phone_number,
    release_incoming_phone_number,
    search_available_numbers,
    send_sms_message,
    send_whatsapp_message,
)

router = APIRouter()
logger = logging.getLogger("kwami-api.channels")


class NumberSearchResponse(BaseModel):
    results: list[dict[str, Any]]


class PhonePurchaseRequest(BaseModel):
    kwami_id: str = Field(alias="kwamiId")
    phone_number: str = Field(alias="phoneNumber")
    display_name: str | None = Field(default=None, alias="displayName")
    country_code: str = Field(default="US", alias="countryCode")


class PhoneReleaseRequest(BaseModel):
    kwami_id: str = Field(alias="kwamiId")
    channel_id: str = Field(alias="channelId")
    release_provider_resources: bool = Field(
        default=True,
        alias="releaseProviderResources",
        description="If true, remove from LiveKit trunks, Twilio SIP trunk, and release the Twilio number.",
    )


class ChannelUpdateRequest(BaseModel):
    channel_id: str = Field(alias="channelId")
    status: str | None = None
    provider_sender: str | None = Field(default=None, alias="providerSender")
    metadata: dict[str, Any] | None = None


class OutboundCallRequest(BaseModel):
    kwami_id: str = Field(alias="kwamiId")
    to_number: str = Field(alias="toNumber")
    channel_id: str | None = Field(default=None, alias="channelId")
    wait_until_answered: bool = Field(default=False, alias="waitUntilAnswered")


class OutboundMessageRequest(BaseModel):
    kwami_id: str = Field(alias="kwamiId")
    to_number: str = Field(alias="toNumber")
    body: str
    channel_id: str | None = Field(default=None, alias="channelId")
    channel_kind: str = Field(default="whatsapp", alias="channelKind")


@router.get("/kwamis/{kwami_id}")
async def get_kwami_channels(
    kwami_id: str,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Return a kwami's runtime config, its channels and its recent call and message events.

    Requires a user JWT; the kwami must belong to the caller."""
    kwami = await get_owned_kwami(user.id, kwami_id)
    return {
        "kwami": {
            "id": kwami["id"],
            "name": kwami.get("name") or "Kwami",
            "runtimeConfig": build_agent_bootstrap_payload(kwami),
        },
        "channels": await list_channels_for_kwami(user.id, kwami_id),
        "events": await recent_events_for_kwami(user.id, kwami_id),
    }


@router.get("/phone/search", response_model=NumberSearchResponse)
async def search_phone_numbers(
    user: Annotated[AuthUser, Depends(require_auth)],
    kwami_id: Annotated[str, Query(alias="kwamiId")],
    country_code: Annotated[str, Query(alias="countryCode")] = settings.twilio_phone_country,
    area_code: Annotated[str | None, Query(alias="areaCode")] = None,
    contains: Annotated[str | None, Query(alias="contains")] = None,
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
):
    """Search Twilio for phone numbers available to buy.

    Requires a user JWT and ownership of `kwamiId`. Filters: `countryCode` (defaults to the configured Twilio country),
    `areaCode`, `contains`, and `limit` (1-20, default 10)."""
    await get_owned_kwami(user.id, kwami_id)
    return NumberSearchResponse(
        results=await search_available_numbers(
            country_code=country_code,
            area_code=area_code,
            contains=contains,
            limit=limit,
        )
    )


@router.post("/phone/purchase")
@limiter.limit(PROVISIONING_LIMIT)
async def purchase_kwami_phone_number(
    request: Request,
    body: PhonePurchaseRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Buy a Twilio number for a kwami and create its voice, WhatsApp and SMS channels.

    Requires a user JWT and is rate-limited as provisioning. Attaches the number to the Twilio SIP trunk and syncs the shared LiveKit trunks;
    if either step fails the call still succeeds and the voice channel is marked `routing_pending` when LiveKit sync fails.
    Returns `voiceChannel`, `whatsappChannel`, `smsChannel` and `sharedInfrastructure`."""
    kwami = await get_owned_kwami(user.id, body.kwami_id)
    phone_number = normalize_phone_number(body.phone_number, body.country_code)

    purchase = await purchase_phone_number(
        phone_number=phone_number,
        friendly_name=body.display_name or f"{kwami.get('name') or 'Kwami'} Line",
    )

    trunk_phone_sid = None
    shared_infra_sync: dict[str, Any] | None = None
    voice_status = "active"
    voice_outbound_ready = bool(settings.livekit_sip_outbound_trunk_id)
    if purchase.get("sid"):
        try:
            trunk_phone_sid = await attach_phone_number_to_sip_trunk(str(purchase["sid"]))
        except Exception as exc:
            logger.warning("Failed to attach number to Twilio SIP trunk: %s", exc)
        try:
            shared_infra_sync = await sync_shared_livekit_trunks(phone_number)
            outbound_state = (
                shared_infra_sync.get("outbound") if isinstance(shared_infra_sync, dict) else {}
            )
            voice_outbound_ready = bool(
                isinstance(outbound_state, dict) and outbound_state.get("synced")
            )
            if not voice_outbound_ready and settings.livekit_sip_outbound_trunk_id:
                voice_status = "routing_pending"
        except Exception as exc:
            voice_status = "routing_pending"
            voice_outbound_ready = False
            shared_infra_sync = {"error": failure_kind(exc), "strategy": "shared_trunks"}
            logger.warning("Failed to sync purchased number to shared LiveKit trunks: %s", exc)

    voice_channel = await upsert_channel(
        user_id=user.id,
        kwami_id=body.kwami_id,
        kind="voice_phone",
        phone_number=phone_number,
        display_name=body.display_name or kwami.get("name"),
        country_code=body.country_code,
        status=voice_status,
        capabilities={"voice": True, "outbound": voice_outbound_ready},
        metadata={
            "twilioSipTrunkPhoneSid": trunk_phone_sid,
            "sharedInfrastructure": shared_infra_sync,
        },
        provider_channel_sid=str(purchase.get("sid") or ""),
        livekit_outbound_trunk_id=settings.livekit_sip_outbound_trunk_id,
    )
    whatsapp_channel = await upsert_channel(
        user_id=user.id,
        kwami_id=body.kwami_id,
        kind="whatsapp",
        phone_number=phone_number,
        display_name=body.display_name or kwami.get("name"),
        country_code=body.country_code,
        # Not until Twilio and Meta have registered the number as a WhatsApp sender,
        # which is done by hand in Twilio's console.
        status="pending",
        capabilities={"whatsapp": True, "requiresApproval": True},
        metadata={
            "note": "WhatsApp sender linked to this kwami phone line.",
            "sharedInfrastructure": {
                "phoneProvisionedByPlatform": True,
                "routingStrategy": "provider_webhooks",
            },
        },
        provider_channel_sid=str(purchase.get("sid") or ""),
        provider_sender=f"whatsapp:{phone_number}",
        livekit_outbound_trunk_id=settings.livekit_sip_outbound_trunk_id,
    )
    sms_channel = await upsert_channel(
        user_id=user.id,
        kwami_id=body.kwami_id,
        kind="sms",
        phone_number=phone_number,
        display_name=body.display_name or kwami.get("name"),
        country_code=body.country_code,
        status="active",
        capabilities={"sms": True},
        metadata={
            "note": "SMS sender linked to this kwami phone line.",
            "sharedInfrastructure": {
                "phoneProvisionedByPlatform": True,
                "routingStrategy": "provider_webhooks",
            },
        },
        provider_channel_sid=str(purchase.get("sid") or ""),
        provider_sender=phone_number,
        livekit_outbound_trunk_id=settings.livekit_sip_outbound_trunk_id,
    )
    return {
        "voiceChannel": voice_channel,
        "whatsappChannel": whatsapp_channel,
        "smsChannel": sms_channel,
        "sharedInfrastructure": shared_infra_sync,
    }


@router.post("/phone/release")
@limiter.limit(PROVISIONING_LIMIT)
async def release_kwami_phone_number(
    request: Request,
    body: PhoneReleaseRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Drop voice + WhatsApp channel rows and optionally release the Twilio number and shared trunk state."""
    try:
        await get_owned_kwami(user.id, body.kwami_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        anchor = await get_channel(user.id, body.channel_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Channel not found") from exc

    if anchor["kwami_id"] != body.kwami_id:
        raise HTTPException(status_code=400, detail="Channel does not belong to this kwami")

    incoming_sid = (anchor.get("provider_channel_sid") or "").strip()
    rows = (
        await list_channels_sharing_twilio_incoming(user.id, body.kwami_id, incoming_sid)
        if incoming_sid
        else [anchor]
    )
    phone_e164 = anchor["phone_number"]
    channel_ids = [str(r["id"]) for r in rows]

    trunk_attach_sid: str | None = None
    for row in rows:
        if row.get("kind") == "voice_phone":
            meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            raw = meta.get("twilioSipTrunkPhoneSid") if meta else None
            if isinstance(raw, str) and raw.strip():
                trunk_attach_sid = raw.strip()
            break

    provider_steps: dict[str, Any] = {"livekit": None, "twilioTrunk": None, "twilioIncoming": None}

    if body.release_provider_resources and phone_e164:
        try:
            provider_steps["livekit"] = await remove_phone_from_shared_livekit_trunks(phone_e164)
        except Exception as exc:
            logger.warning("LiveKit trunk cleanup failed (continuing): %s", exc)
            provider_steps["livekit"] = {"error": failure_kind(exc)}

        if incoming_sid:
            try:
                await detach_phone_number_from_sip_trunk(trunk_attach_sid or "")
                provider_steps["twilioTrunk"] = "detached" if trunk_attach_sid else "skipped"
            except Exception as exc:
                logger.warning("Twilio SIP trunk detach failed (continuing): %s", exc)
                provider_steps["twilioTrunk"] = {"error": failure_kind(exc)}

            try:
                await release_incoming_phone_number(incoming_sid)
                provider_steps["twilioIncoming"] = "released"
            except Exception as exc:
                err_t = extract_twilio_error(exc)
                logger.warning("Twilio incoming release failed: %s", exc)
                raise HTTPException(
                    status_code=502,
                    detail=f"Could not release phone number in Twilio: {err_t[1] or exc}",
                ) from exc

    await delete_kwami_channels(user.id, channel_ids)
    return {
        "ok": True,
        "removedChannelIds": channel_ids,
        "provider": provider_steps,
    }


@router.post("/whatsapp/configure")
async def configure_whatsapp_channel(
    request: ChannelUpdateRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Update the status or metadata of a WhatsApp channel.

    Requires a user JWT and a channel the caller owns. Metadata is merged into the existing metadata.
    Responds 400 if the channel is not a WhatsApp channel, or for a sender other than its own number."""
    channel = await get_channel(user.id, request.channel_id)
    if channel["kind"] != "whatsapp":
        raise HTTPException(status_code=400, detail="Channel is not a WhatsApp sender")
    # Inbound messages are routed by this address, whoever's channel carries it: another
    # number here would receive that number's messages, and send as it.
    sender = f"whatsapp:{channel['phone_number']}"
    if request.provider_sender and request.provider_sender != sender:
        raise HTTPException(status_code=400, detail="The sender must be this channel's number")
    updated = await update_channel(
        channel["id"],
        user_id=user.id,
        updates={
            "status": request.status or channel["status"],
            "provider_sender": sender,
            "metadata": {**(channel.get("metadata") or {}), **(request.metadata or {})},
        },
    )
    return {"channel": updated}


@router.post("/calls/outbound")
async def start_outbound_call(
    request: OutboundCallRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Place an outbound call from the kwami's phone number through LiveKit SIP, with the agent in the room.

    Requires a user JWT. Uses `channelId` or the kwami's voice channel; responds 400 for an invalid `toNumber` and 404 if there is no phone channel.
    Records a call event (status `queued`, or `failed` with the provider error if placing the call raises) and returns it with `conversationId`."""
    kwami = await get_owned_kwami(user.id, request.kwami_id)
    try:
        to_number = normalize_phone_number(request.to_number, settings.twilio_phone_country)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    channel = (
        await get_channel(user.id, request.channel_id)
        if request.channel_id
        else await get_channel_by_kind(user.id, request.kwami_id, "voice_phone")
    )
    if not channel:
        raise HTTPException(status_code=404, detail="No phone channel configured for this kwami")

    contact = await ensure_contact(
        user_id=user.id,
        kwami_id=request.kwami_id,
        phone_number=to_number,
    )
    conversation = await ensure_conversation(
        user_id=user.id,
        kwami_id=request.kwami_id,
        channel_id=channel["id"],
        kind="call",
        contact_id=contact["id"],
        metadata={"channelKind": "voice_phone"},
    )

    try:
        outbound = await create_outbound_call(
            kwami_id=request.kwami_id,
            phone_number=to_number,
            caller_id=channel["phone_number"],
            participant_name=kwami.get("name") or "Kwami",
            wait_until_answered=request.wait_until_answered,
        )
        event = await create_call_event(
            conversation_id=conversation["id"],
            channel_id=channel["id"],
            user_id=user.id,
            kwami_id=request.kwami_id,
            direction="outbound",
            provider_call_sid=outbound["provider_call_sid"],
            livekit_room_name=outbound["room_name"],
            participant_identity=outbound["participant_identity"],
            from_number=channel["phone_number"],
            to_number=to_number,
            status="queued",
            provider_payload={
                "waitUntilAnswered": request.wait_until_answered,
                "agentDispatchId": outbound.get("agent_dispatch_id"),
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        error_code, error_message = extract_twilio_error(exc)
        await create_call_event(
            conversation_id=conversation["id"],
            channel_id=channel["id"],
            user_id=user.id,
            kwami_id=request.kwami_id,
            direction="outbound",
            provider_call_sid=None,
            livekit_room_name=None,
            participant_identity=None,
            from_number=channel["phone_number"],
            to_number=to_number,
            status="failed",
            error_code=error_code,
            error_message=error_message,
            provider_payload={"error": str(exc)},
        )
        raise

    return {"call": event, "conversationId": conversation["id"]}


@router.post("/calls/twilio-direct")
async def start_twilio_direct_test_call(
    request: OutboundCallRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Place an outbound call using Twilio Voice REST only (no LiveKit room or agent)."""
    await get_owned_kwami(user.id, request.kwami_id)
    try:
        to_number = normalize_phone_number(request.to_number, settings.twilio_phone_country)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    channel = (
        await get_channel(user.id, request.channel_id)
        if request.channel_id
        else await get_channel_by_kind(user.id, request.kwami_id, "voice_phone")
    )
    if not channel:
        raise HTTPException(status_code=404, detail="No phone channel configured for this kwami")

    contact = await ensure_contact(
        user_id=user.id,
        kwami_id=request.kwami_id,
        phone_number=to_number,
    )
    conversation = await ensure_conversation(
        user_id=user.id,
        kwami_id=request.kwami_id,
        channel_id=channel["id"],
        kind="call",
        contact_id=contact["id"],
        metadata={"channelKind": "voice_phone"},
    )

    try:
        twilio_result = await place_direct_pstn_test_call(
            to_e164=to_number,
            from_e164=channel["phone_number"],
        )
        event = await create_call_event(
            conversation_id=conversation["id"],
            channel_id=channel["id"],
            user_id=user.id,
            kwami_id=request.kwami_id,
            direction="outbound",
            provider_call_sid=twilio_result.get("sid"),
            livekit_room_name=None,
            participant_identity=None,
            from_number=channel["phone_number"],
            to_number=to_number,
            status="queued",
            provider_payload={
                "mode": "twilio_direct",
                "twilioStatus": twilio_result.get("status"),
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        error_code, error_message = extract_twilio_error(exc)
        await create_call_event(
            conversation_id=conversation["id"],
            channel_id=channel["id"],
            user_id=user.id,
            kwami_id=request.kwami_id,
            direction="outbound",
            provider_call_sid=None,
            livekit_room_name=None,
            participant_identity=None,
            from_number=channel["phone_number"],
            to_number=to_number,
            status="failed",
            error_code=error_code,
            error_message=error_message,
            provider_payload={"mode": "twilio_direct", "error": str(exc)},
        )
        raise HTTPException(
            status_code=502,
            detail=error_message or str(exc),
        ) from exc

    return {"call": event, "conversationId": conversation["id"]}


@router.post("/messages/outbound")
async def send_outbound_message(
    request: OutboundMessageRequest,
    user: Annotated[AuthUser, Depends(require_auth)],
):
    """Send an SMS or WhatsApp message from a kwami's channel via Twilio.

    Requires a user JWT. `channelKind` is `whatsapp` (default) or `sms`; 400 for an empty body or other kind, 404 if the channel is missing,
    503 if no sender is configured, 409 if the WhatsApp sender is not active or sandbox (or Twilio error 63007), 502 on other Twilio failures.
    Returns the stored message event and `conversationId`."""
    if not request.body.strip():
        raise HTTPException(status_code=400, detail="Message body is required")

    await get_owned_kwami(user.id, request.kwami_id)
    to_number = normalize_phone_number(request.to_number, settings.twilio_phone_country)
    channel_kind = (request.channel_kind or "whatsapp").strip().lower()
    if channel_kind not in {"whatsapp", "sms"}:
        raise HTTPException(status_code=400, detail="channelKind must be 'whatsapp' or 'sms'")

    channel = (
        await get_channel(user.id, request.channel_id)
        if request.channel_id
        else await get_channel_by_kind(user.id, request.kwami_id, channel_kind)
    )
    if not channel:
        if channel_kind == "sms":
            raise HTTPException(status_code=404, detail="No SMS channel configured for this kwami")
        raise HTTPException(status_code=404, detail="No WhatsApp channel configured for this kwami")

    if channel_kind == "whatsapp":
        raw_sender = (channel.get("provider_sender") or settings.twilio_whatsapp_from or "").strip()
        if raw_sender and not raw_sender.startswith("whatsapp:"):
            # Accept bare E.164 numbers in config and coerce to Twilio WhatsApp format.
            from_address = f"whatsapp:{raw_sender}"
        else:
            from_address = raw_sender
        if not from_address:
            raise HTTPException(status_code=503, detail="No WhatsApp sender is configured")
        to_address = f"whatsapp:{to_number}"
    else:
        from_address = str(channel.get("phone_number") or "").strip()
        if not from_address:
            raise HTTPException(status_code=503, detail="No SMS sender is configured")
        to_address = to_number

    if channel_kind == "whatsapp" and channel["status"] not in {"active", "sandbox"}:
        raise HTTPException(
            status_code=409,
            detail="WhatsApp sender is not ready. Complete Twilio/Meta setup first.",
        )

    contact = await ensure_contact(
        user_id=user.id,
        kwami_id=request.kwami_id,
        phone_number=to_number,
        whatsapp_address=f"whatsapp:{to_number}" if channel_kind == "whatsapp" else None,
    )
    conversation = await ensure_conversation(
        user_id=user.id,
        kwami_id=request.kwami_id,
        channel_id=channel["id"],
        kind="whatsapp",
        contact_id=contact["id"],
        metadata={"channelKind": channel_kind},
    )

    try:
        if channel_kind == "sms":
            message = await send_sms_message(
                from_number=from_address,
                to_number=to_address,
                body=request.body.strip(),
            )
        else:
            message = await send_whatsapp_message(
                from_address=from_address,
                to_address=to_address,
                body=request.body.strip(),
            )
        event = await create_message_event(
            conversation_id=conversation["id"],
            channel_id=channel["id"],
            contact_id=contact["id"],
            user_id=user.id,
            kwami_id=request.kwami_id,
            direction="outbound",
            provider_message_sid=message["sid"],
            provider_status=message["status"],
            from_address=message["from"],
            to_address=message["to"],
            body=request.body.strip(),
        )
    except Exception as exc:
        error_code, error_message = extract_twilio_error(exc)
        await create_message_event(
            conversation_id=conversation["id"],
            channel_id=channel["id"],
            contact_id=contact["id"],
            user_id=user.id,
            kwami_id=request.kwami_id,
            direction="outbound",
            provider_message_sid=None,
            provider_status="failed",
            from_address=from_address,
            to_address=to_address,
            body=request.body.strip(),
            error_code=error_code,
            error_message=error_message,
            provider_payload={"error": str(exc)},
        )
        if channel_kind == "whatsapp" and error_code == "63007":
            raise HTTPException(
                status_code=409,
                detail=(
                    "WhatsApp sender is not available in Twilio. "
                    "Set an approved sender (for example whatsapp:+...) in this channel."
                ),
            ) from exc
        raise HTTPException(
            status_code=502,
            detail=error_message or str(exc),
        ) from exc
    return {"message": event, "conversationId": conversation["id"]}

"""SendGrid helpers for outbound email and inbound webhook verification."""

from __future__ import annotations

import base64
import logging
import time
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

from src.core.config import settings
from src.core.errors import ExternalServiceError

logger = logging.getLogger("kwami-api.sendgrid")

SENDGRID_SEND_URL = "https://api.sendgrid.com/v3/mail/send"


async def send_email(
    *,
    from_address: str,
    to_addresses: list[str],
    subject: str,
    body_text: str = "",
    body_html: str = "",
    cc_addresses: list[str] | None = None,
    reply_to: str | None = None,
) -> str | None:
    """Send an email via the SendGrid v3 Mail Send API.

    Returns the SendGrid ``X-Message-Id``, if it gave one. A refusal raises
    ``ExternalServiceError``: returning quietly told the user their mail was sent.
    """
    if not settings.sendgrid_api_key:
        raise RuntimeError("SENDGRID_API_KEY is not configured")

    personalizations: dict[str, Any] = {
        "to": [{"email": addr} for addr in to_addresses],
    }
    if cc_addresses:
        personalizations["cc"] = [{"email": addr} for addr in cc_addresses]

    payload: dict[str, Any] = {
        "personalizations": [personalizations],
        "from": {"email": from_address},
        "subject": subject,
        "content": [],
    }

    if body_text:
        payload["content"].append({"type": "text/plain", "value": body_text})
    if body_html:
        payload["content"].append({"type": "text/html", "value": body_html})
    if not payload["content"]:
        payload["content"].append({"type": "text/plain", "value": ""})

    if reply_to:
        payload["reply_to"] = {"email": reply_to}

    headers = {
        "Authorization": f"Bearer {settings.sendgrid_api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(SENDGRID_SEND_URL, json=payload, headers=headers)

    if resp.status_code not in (200, 201, 202):
        logger.error(
            "SendGrid send failed status=%s body=%s",
            resp.status_code,
            resp.text[:500],
        )
        raise ExternalServiceError("The email could not be sent")

    message_id = resp.headers.get("X-Message-Id")
    logger.info("Email sent via SendGrid message_id=%s", message_id)
    return message_id


# The timestamp is part of what SendGrid signs. Without a freshness window it would be
# only an input: one captured delivery would stay valid forever. Five minutes is wide
# enough for ordinary clock skew.
INBOUND_SIGNATURE_MAX_AGE_SECONDS = 300


def verify_inbound_webhook(body: bytes, timestamp: str, signature: str) -> None:
    """Reject any inbound email SendGrid did not sign.

    SendGrid signs `timestamp + the raw body` with ECDSA, and sends both in headers once
    a security policy with a signature is attached to the parse setting. What we hold is
    the policy's public key, in ``SENDGRID_INBOUND_WEBHOOK_SECRET``. Until 2026-12 this
    looked for `token`, `timestamp` and `signature` in the form, which is how Mailgun
    signs: every mail SendGrid delivered was refused.

    Missing configuration fails closed, like ``validate_twilio_request``: the handler
    takes the tenant from the address, so a forged post would land inside a real one.

    Raises ``HTTPException`` rather than returning a bool so a caller cannot forget to
    check the result.
    """
    secret = settings.sendgrid_inbound_webhook_secret
    if not secret:
        logger.error(
            "Inbound email received but SENDGRID_INBOUND_WEBHOOK_SECRET is not configured; "
            "refusing rather than accepting an unverified request"
        )
        raise HTTPException(
            status_code=503,
            detail="SendGrid webhook verification is not configured",
        )

    if not signature or not timestamp:
        raise HTTPException(status_code=401, detail="Missing SendGrid signature")

    try:
        signed_at = int(timestamp)
    except ValueError:
        raise HTTPException(
            status_code=401, detail="Invalid SendGrid signature timestamp"
        ) from None

    # Symmetric: a timestamp far in the future is as suspect as a stale one, and
    # tolerating it would reopen the replay window from the other side.
    if abs(time.time() - signed_at) > INBOUND_SIGNATURE_MAX_AGE_SECONDS:
        logger.warning(
            "Rejecting inbound email signed at %s: outside the freshness window", signed_at
        )
        raise HTTPException(status_code=401, detail="SendGrid signature has expired")

    try:
        key: object = serialization.load_der_public_key(base64.b64decode(secret))
    except ValueError:
        key = None
    if not isinstance(key, ec.EllipticCurvePublicKey):
        logger.error("SENDGRID_INBOUND_WEBHOOK_SECRET is not the public key of a security policy")
        raise HTTPException(
            status_code=503, detail="SendGrid webhook verification is not configured"
        )
    try:
        key.verify(
            base64.b64decode(signature), timestamp.encode() + body, ec.ECDSA(hashes.SHA256())
        )
    except (InvalidSignature, ValueError):
        raise HTTPException(status_code=401, detail="Invalid SendGrid signature") from None

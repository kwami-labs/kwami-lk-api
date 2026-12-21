"""Custody abstraction for kwami Solana wallets."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from src.core.config import settings


@dataclass(slots=True)
class CustodyWalletMaterial:
    public_key: str
    key_ref: str
    provider: str
    metadata: dict


class CustodyError(RuntimeError):
    """Raised when custody operations fail."""


class CustodyService:
    """Managed custody adapter.

    This adapter intentionally never returns private keys to the API layer.
    """

    def __init__(self) -> None:
        self._provider = settings.wallet_custody_provider

    def create_wallet_material(self, *, user_id: str, kwami_id: str) -> CustodyWalletMaterial:
        if not self._provider:
            raise CustodyError("Wallet custody provider is not configured")
        if self._provider == "mock":
            # Deterministic test-friendly public key stub.
            digest = hashlib.sha256(f"{user_id}:{kwami_id}".encode()).hexdigest()
            return CustodyWalletMaterial(
                public_key=f"mock_{digest[:32]}",
                key_ref=f"mock-key-{digest[:24]}",
                provider="mock",
                metadata={"mode": "mock"},
            )

        # No custody provider is implemented. This used to answer with a made-up `sol_...`
        # address, and whatever anybody sent to it would have been lost.
        raise CustodyError(f"Wallet custody provider {self._provider!r} is not supported")


custody_service = CustodyService()

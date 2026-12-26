"""Payment-provider boundary and network-specific deposit validation.

No chain RPC/indexer is integrated in this application yet. Deposit requests
are pending intents. An operator must inspect a supported chain explorer and
verify the transfer before approving it. Format validation is not proof that a
transaction exists or that tokens reached the configured receiving address.
"""

from __future__ import annotations

import re
from hashlib import sha256

from flask import current_app

from ..constants import NETWORKS
from .errors import ServiceError

EVM_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TRON_ADDRESS_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# BSC uses EVM transaction hashes (0x + 32 bytes). TRON transaction IDs are
# 32-byte hex values without the 0x prefix.
BSC_TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
TRON_TX_HASH_RE = re.compile(r"^[a-fA-F0-9]{64}$")
LOCAL_DEMO_TX_ID_RE = re.compile(r"^LOCAL-TEST-(BSC|TRON)-[A-Z0-9-]{3,64}$", re.IGNORECASE)


def validate_network(network: str) -> str:
    if network not in NETWORKS:
        raise ServiceError("Choose a supported payment network.")
    return network


def deposit_address_for(network: str) -> str:
    validate_network(network)
    address = current_app.config["DEPOSIT_ADDRESSES"].get(network, "")
    try:
        return validate_wallet_address(address, network)
    except ServiceError:
        raise ServiceError(f"Deposits on {NETWORKS[network]} are currently unavailable.") from None


def available_deposit_addresses() -> dict[str, str]:
    addresses = {}
    for network in NETWORKS:
        try:
            addresses[network] = deposit_address_for(network)
        except ServiceError:
            continue
    return addresses


def _valid_tron_address(address: str) -> bool:
    if not TRON_ADDRESS_RE.fullmatch(address):
        return False
    decoded = 0
    for character in address:
        decoded = decoded * 58 + BASE58_ALPHABET.index(character)
    raw = decoded.to_bytes(25, "big")
    payload, checksum = raw[:-4], raw[-4:]
    return payload[0] == 0x41 and sha256(sha256(payload).digest()).digest()[:4] == checksum


def validate_wallet_address(address: str, network: str) -> str:
    """Perform format-level checks; on-chain ownership requires a provider."""
    network = validate_network(network)
    address = (address or "").strip()
    is_valid = _valid_tron_address(address) if network == "tron" else bool(
        EVM_ADDRESS_RE.fullmatch(address) and int(address[2:], 16)
    )
    if not is_valid:
        raise ServiceError("That wallet address is not valid for the selected network.")
    return address


def local_demo_tx_ids_enabled() -> bool:
    """Synthetic transaction IDs are allowed only in local/testing mode."""
    return bool(
        current_app.config.get("DEMO_MODE")
        and current_app.config.get("ENV_NAME") in {"development", "testing"}
    )


def is_local_demo_tx_id(value: str | None, network: str | None = None) -> bool:
    cleaned = (value or "").strip()
    match = LOCAL_DEMO_TX_ID_RE.fullmatch(cleaned)
    if not match:
        return False
    return network is None or match.group(1).lower() == network.lower()


def validate_tx_hash(value: str | None, network: str) -> str:
    """Validate a BSC or TRON transaction identifier for the selected chain.

    Development/testing permits an explicitly labelled LOCAL-TEST ID only
    while DEMO_MODE is enabled. Such IDs must never be accepted in production.
    """
    network = validate_network(network)
    cleaned = (value or "").strip()
    if not cleaned:
        raise ServiceError("Enter the blockchain transaction hash.")

    if is_local_demo_tx_id(cleaned, network) and local_demo_tx_ids_enabled():
        return cleaned.upper()

    if network == "bsc":
        if BSC_TX_HASH_RE.fullmatch(cleaned):
            return cleaned.lower()
        raise ServiceError(
            "Enter a valid BSC transaction hash: 0x followed by 64 hexadecimal characters."
        )

    if network == "tron":
        if TRON_TX_HASH_RE.fullmatch(cleaned):
            return cleaned.lower()
        raise ServiceError(
            "Enter a valid TRON transaction ID: 64 hexadecimal characters without 0x."
        )

    raise ServiceError("The transaction hash format is not valid for the selected network.")


def validate_source_address(address: str, network: str) -> str:
    return validate_wallet_address(address, network)


def validate_destination_address(address: str, network: str) -> str:
    return validate_wallet_address(address, network)


class PaymentProviderStub:
    """Documented seam for a real provider client.

    A production chain integration must verify network/chain ID, successful
    receipt, USDT token contract, exact destination, actual token amount,
    sender, confirmation/finality policy, and globally unique transaction ID.
    """

    def create_deposit_intent(self, *, tenant_id: str, user_id: str, amount_cents: int, network: str):
        raise NotImplementedError(
            "Connect a chain indexer/custody provider here; do not credit from browser input."
        )

    def create_payout(self, *, tenant_id: str, request_id: str, amount_cents: int, address: str):
        raise NotImplementedError(
            "Connect a custody/payment provider here."
        )


def demo_mode_enabled() -> bool:
    return bool(current_app.config.get("DEMO_MODE"))

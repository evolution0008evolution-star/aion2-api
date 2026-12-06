"""Staging-only Twitch Bits verification and viewer theme entitlements.

The HTTP routes are present in server.py but are disabled unless both
BITS_COMMERCE_STAGE_ENABLED and TWITCH_ALLOW_SANDBOX are explicitly enabled.
Never use this staging configuration for production transactions.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Any

from curl_cffi import requests as http

try:
    import jwt
except ImportError:  # pragma: no cover - deployment configuration error
    jwt = None

try:
    import psycopg
except ImportError:  # pragma: no cover - deployment configuration error
    psycopg = None


ALL_PREMIUM_SKINS: tuple[str, ...] = (
    "divine",
    "abyss",
    "frost",
    "dragon",
    "amethyst",
    "verdant",
    "storm",
    "astral",
    "christmas",
)

SKU_TO_SKINS: dict[str, tuple[str, ...]] = {
    "skin_divine": ("divine",),
    "skin_abyss": ("abyss",),
    "skin_frost": ("frost",),
    "skin_dragon": ("dragon",),
    "skin_amethyst": ("amethyst",),
    "skin_verdant": ("verdant",),
    "skin_storm": ("storm",),
    "skin_astral": ("astral",),
    "skin_christmas": ("christmas",),
    "skin_bundle_all": ALL_PREMIUM_SKINS,
}

SKU_TO_BITS: dict[str, int] = {
    "skin_divine": 100,
    "skin_abyss": 100,
    "skin_frost": 100,
    "skin_dragon": 100,
    "skin_amethyst": 100,
    "skin_verdant": 100,
    "skin_storm": 100,
    "skin_astral": 100,
    "skin_christmas": 100,
    "skin_bundle_all": 700,
}


class BitsConfigurationError(RuntimeError):
    """Raised when a required server-side setting or dependency is missing."""


class BitsVerificationError(ValueError):
    """Raised when Twitch cannot authoritatively verify a Bits transaction."""


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise BitsConfigurationError(f"{name} is not configured")
    return value


def _secret_bytes() -> bytes:
    """Decode the base64-encoded Twitch Extension shared secret."""
    try:
        secret = base64.b64decode(_required_env("TWITCH_EXT_SECRET"), validate=True)
    except Exception as exc:
        raise BitsConfigurationError("TWITCH_EXT_SECRET is invalid") from exc
    if not secret:
        raise BitsConfigurationError("TWITCH_EXT_SECRET is empty")
    return secret


def _decode_twitch_jwt(token: str) -> dict[str, Any]:
    if not isinstance(token, str) or not token:
        raise BitsVerificationError("Missing Twitch JWT")
    if jwt is None:
        raise BitsConfigurationError("PyJWT is not installed")

    try:
        claims = jwt.decode(
            token,
            _secret_bytes(),
            algorithms=["HS256"],
            options={"verify_aud": False, "require": ["exp"]},
        )
    except Exception as exc:
        raise BitsVerificationError("Invalid or expired Twitch JWT") from exc

    if not isinstance(claims, dict):
        raise BitsVerificationError("Invalid Twitch JWT payload")
    return claims


def verify_extension_viewer_token(token: str) -> dict[str, str]:
    """Verify the Extension JWT and derive identity only from signed claims."""
    claims = _decode_twitch_jwt(token)
    role = str(claims.get("role") or "")
    channel_id = str(claims.get("channel_id") or "")
    twitch_user_id = str(claims.get("user_id") or "")
    opaque_user_id = str(claims.get("opaque_user_id") or "")
    raw_is_unlinked = claims.get('is_unlinked')
    if isinstance(raw_is_unlinked, bool):
        is_unlinked = raw_is_unlinked
    elif isinstance(raw_is_unlinked, str) and raw_is_unlinked.strip().lower() in {'true', 'false'}:
        is_unlinked = raw_is_unlinked.strip().lower() == 'true'
    else:
        raise BitsVerificationError('Twitch identity-link status is missing or invalid')

    if role not in {"viewer", "moderator", "broadcaster"}:
        raise BitsVerificationError("This Twitch session cannot access viewer entitlements")
    if not channel_id.isdigit():
        raise BitsVerificationError("Twitch channel identity is missing or invalid")
    if not twitch_user_id.isdigit() or not opaque_user_id.startswith("U") or is_unlinked:
        raise BitsVerificationError(
            "Share your Twitch identity with this Extension to use personal themes"
        )

    return {
        "twitch_user_id": twitch_user_id,
        "channel_id": channel_id,
        "role": role,
    }


def _get_app_access_token() -> str:
    """Request a server-side app access token for the Extension's Helix calls."""
    client_id = _required_env("TWITCH_CLIENT_ID")
    client_secret = _required_env("TWITCH_CLIENT_SECRET")
    extension_id = _required_env("TWITCH_EXTENSION_ID")
    if client_id != extension_id:
        raise BitsConfigurationError("TWITCH_CLIENT_ID must match TWITCH_EXTENSION_ID")

    response = http.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise BitsConfigurationError("Twitch did not return an app access token")
    return token


def _get_authoritative_transaction(transaction_id: str) -> dict[str, Any]:
    """Fetch one transaction from Helix; do not trust SKU/cost from the browser."""
    extension_id = _required_env("TWITCH_EXTENSION_ID")
    client_id = _required_env("TWITCH_CLIENT_ID")
    if client_id != extension_id:
        raise BitsConfigurationError("TWITCH_CLIENT_ID must match TWITCH_EXTENSION_ID")

    app_token = _get_app_access_token()
    response = http.get(
        "https://api.twitch.tv/helix/extensions/transactions",
        params={"extension_id": extension_id, "id": transaction_id},
        headers={
            "Authorization": f"Bearer {app_token}",
            "Client-Id": client_id,
        },
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BitsVerificationError("Twitch could not confirm this transaction")
    return rows[0]


def verify_bits_receipt(
    receipt_token: str,
    expected_transaction_id: str,
    viewer_claims: dict[str, str],
    callback_domain_id: str,
) -> dict[str, Any]:
    """Verify the signed receipt and cross-check the transaction against Helix.

    Twitch's Extension callback/receipt domain is ``twitch.ext`` + extension ID.
    Helix product_data.domain is ``twitch.ext.`` + extension ID. These formats
    are intentionally checked separately.
    """
    if not isinstance(expected_transaction_id, str) or not expected_transaction_id:
        raise BitsVerificationError("Missing transaction ID")
    if not isinstance(viewer_claims, dict):
        raise BitsVerificationError("Missing authenticated viewer identity")

    twitch_user_id = str(viewer_claims.get("twitch_user_id") or "")
    if not twitch_user_id.isdigit():
        raise BitsVerificationError("Missing authenticated viewer identity")

    extension_id = _required_env("TWITCH_EXTENSION_ID")
    expected_callback_domain = f"twitch.ext{extension_id}"
    expected_helix_domain = f"twitch.ext.{extension_id}"

    if callback_domain_id != expected_callback_domain:
        raise BitsVerificationError("Transaction callback belongs to a different Extension")

    receipt = _decode_twitch_jwt(receipt_token)
    if receipt.get("topic") != "bits_transaction_receipt":
        raise BitsVerificationError("Receipt is not a Twitch Bits transaction")

    # The signed receipt data contains domainID, transactionId and userId.
    # It does NOT contain the product SKU; SKU is read from the Helix record.
    data = receipt.get("data")
    if not isinstance(data, dict):
        raise BitsVerificationError("Receipt payload is missing transaction data")

    receipt_transaction_id = str(data.get("transactionId") or "")
    receipt_user_id = str(data.get("userId") or "")
    receipt_domain_id = str(data.get("domainID") or "")

    if receipt_transaction_id != expected_transaction_id:
        raise BitsVerificationError("Transaction ID does not match the signed receipt")
    if receipt_user_id != twitch_user_id:
        raise BitsVerificationError("Receipt buyer does not match the authorized viewer")
    if receipt_domain_id != expected_callback_domain:
        raise BitsVerificationError("Signed receipt belongs to a different Extension")

    tx = _get_authoritative_transaction(expected_transaction_id)
    product = tx.get("product_data")
    if not isinstance(product, dict):
        raise BitsVerificationError("Helix transaction is missing product details")

    sku = str(product.get("sku") or "")
    helix_user_id = str(tx.get("user_id") or "")
    product_domain = str(product.get("domain") or "")
    cost = product.get("cost")
    if not isinstance(cost, dict):
        raise BitsVerificationError("Helix transaction is missing cost details")

    if str(tx.get("id") or "") != expected_transaction_id:
        raise BitsVerificationError("Helix transaction ID mismatch")
    if tx.get("product_type") != "BITS_IN_EXTENSION":
        raise BitsVerificationError("Helix record is not a Bits Extension transaction")
    if helix_user_id != twitch_user_id:
        raise BitsVerificationError("Helix buyer does not match the authorized viewer")
    helix_broadcaster_id = str(tx.get("broadcaster_id") or "")
    if helix_broadcaster_id != str(viewer_claims.get("channel_id") or ""):
        raise BitsVerificationError("Transaction belongs to a different Twitch channel")
    if product_domain != expected_helix_domain:
        raise BitsVerificationError("Helix transaction belongs to a different Extension")
    if sku not in SKU_TO_SKINS:
        raise BitsVerificationError("Helix transaction contains an unknown theme SKU")
    if str(cost.get("type") or "").lower() != "bits":
        raise BitsVerificationError("Helix transaction has an invalid currency type")

    try:
        bits_amount = int(cost.get("amount"))
    except (TypeError, ValueError):
        bits_amount = 0
    if bits_amount <= 0:
        raise BitsVerificationError("Helix transaction has an invalid Bits amount")
    expected_bits = SKU_TO_BITS.get(sku)
    if expected_bits is None or bits_amount != expected_bits:
        raise BitsVerificationError("Helix transaction Bits amount does not match the catalog price")

    if product.get("broadcast") is not False:
        raise BitsVerificationError("Personal theme products must not be broadcast")

    in_development = product.get("inDevelopment")
    sandbox_enabled = os.environ.get("TWITCH_ALLOW_SANDBOX", "").strip().lower() in {
        "1", "true", "yes"
    }
    if sandbox_enabled and in_development is not True:
        raise BitsVerificationError("Sandbox mode accepts only In Development products")
    if not sandbox_enabled and in_development is True:
        raise BitsVerificationError("In-development products are accepted only in sandbox mode")

    return {
        "transaction_id": expected_transaction_id,
        "twitch_user_id": helix_user_id,
        "sku": sku,
        "skins": SKU_TO_SKINS[sku],
        "in_development": in_development is True,
        "broadcaster_id": helix_broadcaster_id,
        "bits_amount": bits_amount,
    }


def _viewer_storage_key(twitch_user_id: str) -> str:
    if not twitch_user_id.isdigit():
        raise BitsVerificationError("Invalid Twitch user ID")
    key = _required_env("ENTITLEMENT_HMAC_SECRET").encode("utf-8")
    if len(key) < 32:
        raise BitsConfigurationError("ENTITLEMENT_HMAC_SECRET must be at least 32 bytes")
    return hmac.new(key, twitch_user_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _connect():
    if psycopg is None:
        raise BitsConfigurationError("psycopg is not installed")
    return psycopg.connect(_required_env("DATABASE_URL"), connect_timeout=8)


def ensure_schema() -> None:
    """Create commerce tables without touching existing application tables."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bits_transactions (
                    transaction_id TEXT PRIMARY KEY,
                    viewer_key TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS viewer_theme_entitlements (
                    viewer_key TEXT NOT NULL,
                    skin_id TEXT NOT NULL,
                    granted_by_transaction TEXT NOT NULL
                        REFERENCES bits_transactions(transaction_id),
                    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (viewer_key, skin_id)
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_viewer_theme_entitlements_viewer
                ON viewer_theme_entitlements(viewer_key)
                """
            )


def record_verified_purchase(verified: dict[str, Any]) -> dict[str, Any]:
    """Atomically record a verified transaction and grant its skins exactly once."""
    if not isinstance(verified, dict):
        raise BitsVerificationError("Invalid verified transaction")

    transaction_id = str(verified.get("transaction_id") or "")
    twitch_user_id = str(verified.get("twitch_user_id") or "")
    sku = str(verified.get("sku") or "")
    expected_skins = SKU_TO_SKINS.get(sku)
    supplied_skins = tuple(verified.get("skins") or ())

    if not transaction_id or not twitch_user_id.isdigit() or expected_skins is None:
        raise BitsVerificationError("Invalid verified transaction details")
    if supplied_skins != expected_skins:
        raise BitsVerificationError("Verified theme list does not match the product SKU")
    try:
        verified_bits_amount = int(verified.get("bits_amount"))
    except (TypeError, ValueError):
        verified_bits_amount = 0
    if verified_bits_amount != SKU_TO_BITS.get(sku):
        raise BitsVerificationError("Verified Bits amount does not match the product SKU")

    viewer_key = _viewer_storage_key(twitch_user_id)
    ensure_schema()

    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bits_transactions (transaction_id, viewer_key, sku)
                VALUES (%s, %s, %s)
                ON CONFLICT (transaction_id) DO NOTHING
                RETURNING transaction_id
                """,
                (transaction_id, viewer_key, sku),
            )
            inserted = cur.fetchone()
            if not inserted:
                cur.execute(
                    "SELECT viewer_key, sku FROM bits_transactions WHERE transaction_id = %s",
                    (transaction_id,),
                )
                existing = cur.fetchone()
                if not existing or existing[0] != viewer_key or existing[1] != sku:
                    raise BitsVerificationError("This transaction was already used")
                return {"ok": True, "already_processed": True, "skins": list(expected_skins)}

            for skin_id in expected_skins:
                cur.execute(
                    """
                    INSERT INTO viewer_theme_entitlements
                        (viewer_key, skin_id, granted_by_transaction)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (viewer_key, skin_id) DO NOTHING
                    """,
                    (viewer_key, skin_id, transaction_id),
                )

    return {"ok": True, "already_processed": False, "skins": list(expected_skins)}


def list_viewer_skins(twitch_user_id: str) -> list[str]:
    """Return only the authenticated viewer's purchased themes."""
    viewer_key = _viewer_storage_key(twitch_user_id)
    ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT skin_id
                FROM viewer_theme_entitlements
                WHERE viewer_key = %s
                ORDER BY granted_at, skin_id
                """,
                (viewer_key,),
            )
            return [row[0] for row in cur.fetchall()]

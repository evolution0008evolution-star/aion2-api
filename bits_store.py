"""Secure Twitch Bits receipt handling and durable viewer theme entitlements.

This module is intentionally not wired into server.py until DATABASE_URL and the
required Twitch environment settings have been configured and tested.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Any

try:
    import jwt
except ImportError:  # pragma: no cover
    jwt = None

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


SKU_TO_SKINS = {
    "skin_divine": ("divine",),
    "skin_abyss": ("abyss",),
    "skin_frost": ("frost",),
    "skin_dragon": ("dragon",),
    "skin_bundle_all": ("divine", "abyss", "frost", "dragon"),
}


class BitsConfigurationError(RuntimeError):
    pass


class BitsVerificationError(ValueError):
    pass


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise BitsConfigurationError(f"{name} is not configured")
    return value


def _secret_bytes() -> bytes:
    try:
        return base64.b64decode(_required_env("TWITCH_EXT_SECRET"), validate=True)
    except Exception as exc:
        raise BitsConfigurationError("TWITCH_EXT_SECRET is invalid") from exc


def verify_extension_viewer_token(token: str) -> dict[str, str]:
    """Verify the Twitch-signed Extension JWT; never trust a client-supplied user ID."""
    if not isinstance(token, str) or not token:
        raise BitsVerificationError("Missing Twitch Extension authorization token")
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
        raise BitsVerificationError("Invalid or expired Twitch authorization token") from exc

    role = str(claims.get("role") or "")
    channel_id = str(claims.get("channel_id") or "")
    twitch_user_id = str(claims.get("user_id") or "")
    opaque_user_id = str(claims.get("opaque_user_id") or "")

    # A stable numeric Twitch ID is only present after the viewer has shared identity.
    if role not in {"viewer", "moderator", "broadcaster"} or not channel_id:
        raise BitsVerificationError("This Twitch session cannot access viewer entitlements")
    if not twitch_user_id.isdigit():
        raise BitsVerificationError("Share your Twitch identity before using personal themes")
    if claims.get("is_unlinked") is True:
        raise BitsVerificationError("Twitch identity sharing is not active")
    if opaque_user_id.startswith("A-"):
        raise BitsVerificationError("Anonymous Twitch sessions cannot own persistent themes")

    return {"twitch_user_id": twitch_user_id, "channel_id": channel_id, "role": role}


def verify_bits_receipt(
    receipt_token: str,
    expected_transaction_id: str,
    viewer_claims: dict[str, str],
) -> dict[str, Any]:
    """Verify receipt signature, topic, extension domain, transaction and viewer."""
    if not isinstance(receipt_token, str) or not receipt_token:
        raise BitsVerificationError("Missing transaction receipt")
    if not isinstance(expected_transaction_id, str) or not expected_transaction_id:
        raise BitsVerificationError("Missing transaction ID")
    if jwt is None:
        raise BitsConfigurationError("PyJWT is not installed")

    try:
        receipt = jwt.decode(
            receipt_token,
            _secret_bytes(),
            algorithms=["HS256"],
            options={"verify_aud": False, "require": ["exp"]},
        )
    except Exception as exc:
        raise BitsVerificationError("Invalid or expired Twitch transaction receipt") from exc

    extension_id = _required_env("TWITCH_EXTENSION_ID")
    topic = str(receipt.get("topic") or "")
    domain_id = str(receipt.get("domainID") or "")
    data = receipt.get("data") if isinstance(receipt.get("data"), dict) else {}
    product = data.get("product") if isinstance(data.get("product"), dict) else {}

    transaction_id = str(data.get("transactionId") or receipt.get("transactionId") or "")
    receipt_user_id = str(data.get("userId") or receipt.get("userId") or "")
    sku = str(product.get("sku") or data.get("sku") or receipt.get("sku") or "").strip()
    in_development = bool(
        product.get("inDevelopment")
        or data.get("inDevelopment")
        or receipt.get("inDevelopment")
    )

    if topic != "bits_transaction_receipt":
        raise BitsVerificationError("Receipt is not a Twitch Bits transaction")
    if domain_id != f"twitch.ext{extension_id}":
        raise BitsVerificationError("Receipt belongs to a different Twitch Extension")
    if transaction_id != expected_transaction_id:
        raise BitsVerificationError("Transaction ID does not match the signed receipt")
    if not receipt_user_id.isdigit() or receipt_user_id != viewer_claims["twitch_user_id"]:
        raise BitsVerificationError("Transaction viewer does not match the authorized Twitch viewer")
    if in_development and os.environ.get("TWITCH_ALLOW_SANDBOX", "").lower() not in {"1", "true", "yes"}:
        raise BitsVerificationError("Sandbox receipts are disabled")
    if sku not in SKU_TO_SKINS:
        raise BitsVerificationError("Unknown Bits product SKU")

    return {
        "transaction_id": transaction_id,
        "twitch_user_id": receipt_user_id,
        "sku": sku,
        "skins": SKU_TO_SKINS[sku],
        "in_development": in_development,
    }


def _viewer_storage_key(twitch_user_id: str) -> str:
    # Store a keyed pseudonymous identifier instead of a raw Twitch account ID.
    key = _required_env("ENTITLEMENT_HMAC_SECRET").encode("utf-8")
    return hmac.new(key, twitch_user_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _connect():
    if psycopg is None:
        raise BitsConfigurationError("psycopg is not installed")
    dsn = _required_env("DATABASE_URL")
    return psycopg.connect(dsn, connect_timeout=8)


def ensure_schema() -> None:
    """Create the two small commerce tables, without touching existing app data."""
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
                    granted_by_transaction TEXT NOT NULL REFERENCES bits_transactions(transaction_id),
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
    ensure_schema()
    viewer_key = _viewer_storage_key(str(verified["twitch_user_id"]))
    transaction_id = str(verified["transaction_id"])
    sku = str(verified["sku"])
    skins = tuple(verified["skins"])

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
                return {"ok": True, "already_processed": True, "skins": list(skins)}

            for skin_id in skins:
                cur.execute(
                    """
                    INSERT INTO viewer_theme_entitlements
                        (viewer_key, skin_id, granted_by_transaction)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (viewer_key, skin_id) DO NOTHING
                    """,
                    (viewer_key, skin_id, transaction_id),
                )

    return {"ok": True, "already_processed": False, "skins": list(skins)}


def list_viewer_skins(twitch_user_id: str) -> list[str]:
    """Return only the authenticated viewer's purchased themes."""
    ensure_schema()
    viewer_key = _viewer_storage_key(twitch_user_id)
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

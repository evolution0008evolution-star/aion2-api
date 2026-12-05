"""Staging-only Twitch Bits verification and viewer theme entitlements.

Not imported by server.py yet. Real purchases stay disabled until a responsible
adult completes the required Twitch monetization setup and persistent DB checks.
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
    """Derive the buyer from Twitch's signed JWT; never trust a body-supplied ID."""
    claims = _decode_twitch_jwt(token)
    role = str(claims.get("role") or "")
    channel_id = str(claims.get("channel_id") or "")
    twitch_user_id = str(claims.get("user_id") or "")
    opaque_user_id = str(claims.get("opaque_user_id") or "")
    is_unlinked = str(claims.get("is_unlinked", "false")).lower() == "true"

    if role not in {"viewer", "moderator"} or not channel_id:
        raise BitsVerificationError("This Twitch session cannot access viewer entitlements")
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
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise BitsConfigurationError("Twitch did not return an app access token")
    return token


def _get_authoritative_transaction(transaction_id: str) -> dict[str, Any]:
    """Ask Helix for the transaction; client-provided SKU/cost is never trusted."""
    extension_id = _required_env("TWITCH_EXTENSION_ID")
    client_id = _required_env("TWITCH_CLIENT_ID")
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
    rows = response.json().get("data") or []
    if len(rows) != 1:
        raise BitsVerificationError("Twitch could not confirm this transaction")
    return rows[0]


def verify_bits_receipt(
    receipt_token: str,
    expected_transaction_id: str,
    viewer_claims: dict[str, str],
    callback_domain_id: str,
) -> dict[str, Any]:
    """Verify receipt signature and cross-check every grant against Helix."""
    if not isinstance(expected_transaction_id, str) or not expected_transaction_id:
        raise BitsVerificationError("Missing transaction ID")
    extension_id = _required_env("TWITCH_EXTENSION_ID")
    expected_domain = f"twitch.ext{extension_id}"
    if callback_domain_id != expected_domain:
        raise BitsVerificationError("Transaction belongs to a different Extension")

    receipt = _decode_twitch_jwt(receipt_token)
    if receipt.get("topic") != "bits_transaction_receipt":
        raise BitsVerificationError("Receipt is not a Twitch Bits transaction")

    data = receipt.get("data") if isinstance(receipt.get("data"), dict) else {}
    receipt_product = data.get("product") if isinstance(data.get("product"), dict) else {}
    receipt_transaction_id = str(data.get("transactionId") or "")
    receipt_user_id = str(data.get("userId") or "")
    receipt_domain = str(receipt_product.get("domainId") or "")
    receipt_sku = str(receipt_product.get("sku") or "")

    if receipt_transaction_id != expected_transaction_id:
        raise BitsVerificationError("Transaction ID does not match the signed receipt")
    if receipt_user_id != viewer_claims["twitch_user_id"]:
        raise BitsVerificationError("Receipt buyer does not match the authorized viewer")
    if receipt_domain and receipt_domain != expected_domain:
        raise BitsVerificationError("Receipt belongs to a different Extension")

    # Helix is authoritative for SKU, buyer, extension domain, cost and development mode.
    tx = _get_authoritative_transaction(expected_transaction_id)
    product = tx.get("product_data") if isinstance(tx.get("product_data"), dict) else {}
    sku = str(product.get("sku") or "")
    user_id = str(tx.get("user_id") or "")
    product_domain = str(product.get("domain") or "")
    cost = product.get("cost") if isinstance(product.get("cost"), dict) else {}

    if str(tx.get("id") or "") != expected_transaction_id:
        raise BitsVerificationError("Helix transaction ID mismatch")
    if tx.get("product_type") != "BITS_IN_EXTENSION":
        raise BitsVerificationError("Helix record is not a Bits Extension transaction")
    if user_id != viewer_claims["twitch_user_id"]:
        raise BitsVerificationError("Helix buyer does not match the authorized viewer")
    if product_domain != expected_domain:
        raise BitsVerificationError("Helix transaction belongs to a different Extension")
    if sku != receipt_sku or sku not in SKU_TO_SKINS:
        raise BitsVerificationError("Receipt SKU does not match an allowed product")
    if str(cost.get("type") or "").lower() != "bits" or int(cost.get("amount") or 0) <= 0:
        raise BitsVerificationError("Helix transaction has an invalid Bits cost")
    if product.get("broadcast") is not False:
        raise BitsVerificationError("Personal theme products must not be broadcast")
    if bool(product.get("inDevelopment")) is False and os.environ.get(
        "TWITCH_ALLOW_SANDBOX", ""
    ).lower() in {"1", "true", "yes"}:
        # A development server may accept released transactions only when explicitly
        # switched out of sandbox mode; this prevents accidental real-purchase testing.
        raise BitsVerificationError("Non-development product rejected in sandbox mode")

    in_development = bool(product.get("inDevelopment"))
    if not in_development and os.environ.get("TWITCH_ALLOW_SANDBOX", "").lower() in {
        "1", "true", "yes"
    }:
        raise BitsVerificationError("Sandbox mode accepts only in-development products")

    return {
        "transaction_id": expected_transaction_id,
        "twitch_user_id": user_id,
        "sku": sku,
        "skins": SKU_TO_SKINS[sku],
        "in_development": in_development,
        "broadcaster_id": str(tx.get("broadcaster_id") or ""),
    }


def _viewer_storage_key(twitch_user_id: str) -> str:
    key = _required_env("ENTITLEMENT_HMAC_SECRET").encode("utf-8")
    return hmac.new(key, twitch_user_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _connect():
    if psycopg is None:
        raise BitsConfigurationError("psycopg is not installed")
    return psycopg.connect(_required_env("DATABASE_URL"), connect_timeout=8)


def ensure_schema() -> None:
    """Create commerce tables without touching existing application data."""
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

"""Safe preflight for the dedicated AION DAEVA HUB Bits staging service.

This checks configuration and connectivity only. It does not create transactions,
grant skins, or enable Bits routes.
"""
from __future__ import annotations

import os
import sys

import bits_store


def main() -> int:
    required = (
        "DATABASE_URL",
        "TWITCH_EXT_SECRET",
        "TWITCH_EXTENSION_ID",
        "TWITCH_CLIENT_ID",
        "TWITCH_CLIENT_SECRET",
        "ENTITLEMENT_HMAC_SECRET",
    )
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        print("PREFLIGHT_FAILED: missing environment variable(s): " + ", ".join(missing))
        return 2

    if os.environ["TWITCH_CLIENT_ID"].strip() != os.environ["TWITCH_EXTENSION_ID"].strip():
        print("PREFLIGHT_FAILED: TWITCH_CLIENT_ID does not match TWITCH_EXTENSION_ID")
        return 2
    print("CONFIG_REQUIRED_VARIABLES_OK")
    print("TWITCH_CLIENT_ID_MATCH_OK")

    try:
        bits_store._secret_bytes()
        print("TWITCH_EXTENSION_SECRET_FORMAT_OK")
    except Exception as exc:
        print("PREFLIGHT_FAILED: Extension secret validation (" + type(exc).__name__ + ")")
        return 3

    try:
        bits_store._viewer_storage_key("0")
        print("ENTITLEMENT_HMAC_SECRET_OK")
    except Exception as exc:
        print("PREFLIGHT_FAILED: HMAC secret validation (" + type(exc).__name__ + ")")
        return 3

    try:
        bits_store.ensure_schema()
        print("BITS_STAGING_DATABASE_OK")
    except Exception as exc:
        print("PREFLIGHT_FAILED: PostgreSQL connection/schema (" + type(exc).__name__ + ")")
        return 4

    try:
        token = bits_store._get_app_access_token()
        if not token:
            print("PREFLIGHT_FAILED: Twitch OAuth returned no app token")
            return 5
        print("TWITCH_APP_ACCESS_TOKEN_OK")
    except Exception as exc:
        print("PREFLIGHT_FAILED: Twitch OAuth credentials/request (" + type(exc).__name__ + ")")
        return 5

    try:
        import server
        if server.BITS_ROUTES_ENABLED:
            print("PREFLIGHT_FAILED: Bits routes must remain disabled during preflight")
            return 6
        print("BITS_ROUTES_STILL_DISABLED")
    except Exception as exc:
        print("PREFLIGHT_FAILED: staging server gate check (" + type(exc).__name__ + ")")
        return 6

    print("BITS_STAGING_PREFLIGHT_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

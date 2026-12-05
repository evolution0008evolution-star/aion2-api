# AION DAEVA HUB — Bits Commerce Staging

This branch is for staging only. It must not be used to process public production purchases.

## Products

Classic is free. The nine premium skins and their exact Bits prices are:

| Product | SKU | Bits | Granted skin |
|---|---|---:|---|
| Divine Wings | `skin_divine` | 100 | `divine` |
| Abyssal Legion | `skin_abyss` | 100 | `abyss` |
| Aether Frost | `skin_frost` | 100 | `frost` |
| Balaur Dragonic | `skin_dragon` | 100 | `dragon` |
| Mystic Amethyst | `skin_amethyst` | 100 | `amethyst` |
| Verdant Sovereign | `skin_verdant` | 100 | `verdant` |
| Storm Azure | `skin_storm` | 100 | `storm` |
| Astral Void | `skin_astral` | 100 | `astral` |
| Christmas Edition | `skin_christmas` | 100 | `christmas` |
| All Skins Bundle | `skin_bundle_all` | 700 | all nine premium skins |

The backend checks the SKU and the exact Bits amount against this catalog. It never trusts a price or SKU supplied by the browser.

## Staging gate

The `/viewer/themes` and `/verify-bits` routes return HTTP 503 unless both server-side variables are explicitly enabled:

- `BITS_COMMERCE_STAGE_ENABLED=true`
- `TWITCH_ALLOW_SANDBOX=true`

Keep both disabled until the staging environment variables and tests are reviewed. The sandbox flag is only for products marked **In Development** and a non-Released Extension test version. Twitch documents that these test product exchanges do not deduct Bits from the developer's or test viewer's Bits balance. Released versions do not receive In Development products from `getProducts`.

Do not set `TWITCH_ALLOW_SANDBOX=true` on a production service. This staging code is not a production payment configuration.

## Required server-side environment variables

Set these only in the Render Environment settings of the dedicated staging service. Never commit or paste their values into source control or chat.

- `DATABASE_URL` — the Internal Database URL for the dedicated staging PostgreSQL database.
- `TWITCH_EXT_SECRET` — the Base64-encoded Extension shared secret.
- `TWITCH_EXTENSION_ID` — the Extension ID.
- `TWITCH_CLIENT_ID` — must match `TWITCH_EXTENSION_ID`.
- `TWITCH_CLIENT_SECRET` — server-side OAuth client secret used to request the app access token for Helix.
- `ENTITLEMENT_HMAC_SECRET` — a random secret of at least 32 bytes used to derive pseudonymous viewer keys.
- `BITS_COMMERCE_STAGE_ENABLED` — leave false/unset until ready for staging route tests.
- `TWITCH_ALLOW_SANDBOX` — leave false/unset until ready for development-product sandbox tests.

## Verification and storage

1. The browser sends the current Twitch Extension JWT in `X-Extension-JWT`.
2. The backend verifies the JWT signature and derives the linked Twitch user ID from the signed claims. It never accepts a viewer ID from request JSON.
3. The backend verifies the signed Bits receipt (`topic=bits_transaction_receipt`) and matches its transaction ID, user ID, and callback domain.
4. The backend queries Twitch Helix for the authoritative transaction. It checks the buyer, broadcaster, Extension domain, SKU, Bits currency, exact catalog amount, and Broadcast=false.
5. The backend records the transaction and grants the matched skins in PostgreSQL in an idempotent operation. Duplicate transaction IDs cannot grant another purchase.
6. `GET /viewer/themes` returns only the authenticated viewer's purchased skins.

The database stores an HMAC of the numeric Twitch user ID, not the raw ID. It stores transaction IDs, SKUs, and granted skin IDs. Do not put Extension secrets, OAuth client secrets, database URLs, or payment/tax information in Git or frontend code.

## Twitch product configuration

For personal cosmetic items, set **Broadcast = No**. Keep the nine individual products at 100 Bits and the All Skins Bundle at 700 Bits. In Development = Yes is appropriate for the non-Released testing phase; it is not a public-release setting.

## Validation checklist before any release

- Verify catalog mapping and price checks with unit tests.
- Confirm PostgreSQL is the dedicated staging database.
- Confirm the stage routes return 503 with either safety flag absent.
- Validate a legitimate Twitch development transaction end-to-end before any entitlement is granted.
- Test duplicate transaction IDs, invalid/expired JWTs, missing identity link, mismatched viewer, mismatched broadcaster, wrong Extension domain, unknown SKU, wrong price, Broadcast=true, and a bundle transaction.
- Test the frontend only processes `initiator === "current_user"`.
- Keep production deployment, public Bits products, payouts, and monetization onboarding separate from this staging work.

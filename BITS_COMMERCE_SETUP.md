# Viewer Bits Themes — staged backend work

This folder contains a staging-only implementation. It is not deployed and does not change the running AION DAEVA HUB service. `bits_store.py` must remain disconnected from `server.py` until the end-to-end testing gates below pass.

## Goal

Persist personal theme ownership against the Twitch account that completed the Bits transaction. Classic remains free. Individual products use these SKUs:

- `skin_divine` → `divine`
- `skin_abyss` → `abyss`
- `skin_frost` → `frost`
- `skin_dragon` → `dragon`
- Optional `skin_bundle_all` → all four premium themes

## Safety gates before wiring routes

1. A parent/legal guardian must handle Twitch developer monetization onboarding, tax, payout, and financial details whenever required for an under-18 developer. Do not put credentials, payment information, tax information, or secrets in source control or chat.
2. Use a persistent PostgreSQL database for entitlements. Do not store purchase ownership in the Render Web Service filesystem or process memory.
3. Keep all of these values server-side in the hosting provider's environment settings. Never put them in browser JavaScript or Git:
   - `DATABASE_URL`
   - `TWITCH_EXT_SECRET`
   - `TWITCH_EXTENSION_ID`
   - `TWITCH_CLIENT_ID` (must match the Extension ID)
   - `TWITCH_CLIENT_SECRET` (server-side only; used to request an app access token for Helix transaction verification)
   - `ENTITLEMENT_HMAC_SECRET` (a long random secret; the code requires at least 32 bytes)
   - `TWITCH_ALLOW_SANDBOX=true` only during an approved sandbox test; remove/disable it for production.
4. Install the packages in `requirements.txt`: `curl_cffi`, `PyJWT`, and `psycopg[binary]`.
5. The frontend must send the current Twitch Extension JWT in the `X-Extension-JWT` header. The backend must derive the account ID from the verified JWT, never from a JSON body field.
6. The frontend transaction handler must process only callbacks where `initiator === "current_user"`. The Bits products for personal cosmetics must have Broadcast disabled (`is_broadcast=false` in the product catalog / `broadcast=false` in the Helix transaction record).
7. Test only with Bits products marked **In Development** and an Extension version in testing/hosted-testing. Twitch's documentation says development products do not deduct Bits during testing when the Extension version is not Released. Do not use a production Bits product for tests.

## Twitch receipt and Helix field formats

The signed Bits receipt JWT has `topic="bits_transaction_receipt"`. Its `data` object contains `domainID`, `transactionId`, and `userId`; it does not provide the SKU used for the entitlement grant. The code checks those signed fields and obtains the SKU, buyer, currency, amount, product domain, broadcaster, and `broadcast` setting from the authoritative Helix transaction response.

Twitch documents two different domain strings, and the code intentionally checks them separately:

- Extension callback / receipt `domainID`: `twitch.ext` + Extension ID (no extra dot after `ext`).
- Helix `product_data.domain`: `twitch.ext.` + Extension ID (with a dot after `ext`).

The Helix request must include both `extension_id` and the transaction `id`. The app access token's Client ID must match the Extension ID.

## Data handling

The database stores a keyed HMAC of the Twitch numeric user ID rather than the raw ID, plus the transaction ID, SKU, and purchased skin IDs. No Twitch password, access token, Extension secret, or payment details are stored. A transaction ID is unique, so replays cannot grant the same purchase again. The verified transaction buyer and broadcaster must match the signed Extension JWT context.

## Staged backend route contract

The staging branch now contains these routes in `server.py`. They are not deployed while the branch remains separate from `main`.

### `POST /verify-bits`

Required header:

- `X-Extension-JWT: <latest auth.token from Twitch.ext.onAuthorized>`

Expected JSON body from the Twitch `onTransactionComplete` callback:

- `transactionReceipt`
- `transactionID`
- `domainID`

The frontend must call this route only when `transaction.initiator === "current_user"`. The backend independently verifies the signed JWT, receipt, transaction ID, domain, buyer, broadcaster/channel, SKU, Bits cost, and `broadcast=false`; it never accepts a viewer ID or SKU from the request body.

A successful response contains `ok`, `already_processed`, and the unlocked `skins`. Repeated delivery of the same transaction for the same buyer is idempotent.

### `GET /viewer/themes`

Required header:

- `X-Extension-JWT: <latest auth.token from Twitch.ext.onAuthorized>`

Returns `{ "ok": true, "skins": [...] }` for the identity-linked Twitch account in the verified JWT. It does not accept a user ID in the query string or request body.

Both routes require the persistent database and the server-side secrets listed above. Until those are configured in a dedicated staging environment, a 503 response is expected. The old unauthenticated receipt-only behavior has been removed from the staging branch.

## Current limitations

- `bits_store.py` contains isolated verification/storage functions only.
- It is deliberately not imported by `server.py`; the live API remains unchanged.
- No backend routes, frontend purchase UI, or Bits product catalog entries are included in these files.
- The receipt/Helix flow still needs a real Twitch development transaction test before routes can be connected.
- The PostgreSQL schema has not been created or tested against a staging database.
- Do not set `SKIN_COMMERCE=true` or unlock themes based on localStorage. Entitlement state must come from the verified backend response.

## Safe implementation order

1. Validate the receipt parser and Helix field checks using a Twitch development transaction.
2. Create and test persistent PostgreSQL storage in staging.
3. Add authenticated backend routes that read `X-Extension-JWT`, verify the receipt, record the transaction atomically, and return the authenticated viewer's own themes.
4. Add frontend handling for `onAuthorized` and `onTransactionComplete`; process only `current_user` callbacks and refresh entitlements from the backend.
5. Test duplicate callbacks, invalid receipts, a different buyer, a different channel, wrong Extension domain, broadcast-enabled products, unknown SKUs, and a bundle purchase.
6. Only after all tests pass, review the draft PR. Do not merge or deploy this staging module before the gates pass.

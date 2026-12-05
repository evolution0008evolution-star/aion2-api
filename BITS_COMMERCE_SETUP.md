# Viewer Bits Themes — staged backend work

This branch is a staging-only implementation. It is not deployed and does not change the running AION DAEVA HUB service.

## Goal

Persist personal theme ownership against the Twitch account that completed the Bits transaction. Classic remains free. Individual products use the existing SKUs; the optional bundle SKU is `skin_bundle_all`.

## Safety gates before wiring routes

1. A parent/legal guardian must handle any Twitch developer monetization onboarding, tax, payout, and financial details when required for an under-18 developer. Do not enter those details in source control or chat.
2. Create and test a persistent PostgreSQL database in the same Render region as the Web Service. Do not use the Web Service filesystem for entitlements.
3. Set these server-side environment variables in Render (never in browser JavaScript or Git):
   - `DATABASE_URL`
   - `TWITCH_EXT_SECRET`
   - `TWITCH_EXTENSION_ID`
   - `TWITCH_CLIENT_ID` (must match the Extension ID)
   - `TWITCH_CLIENT_SECRET` (server-side only; used to request an app access token for Helix transaction verification)
   - `ENTITLEMENT_HMAC_SECRET` (a long random secret generated and stored by the responsible adult)
   - `TWITCH_ALLOW_SANDBOX=true` only during an approved sandbox test; remove/disable it for production.
4. `requirements.txt` in this branch now includes `psycopg[binary]` for PostgreSQL access.
5. The frontend must send the current Twitch Extension JWT in `X-Extension-JWT`; the backend must derive the account ID from the verified JWT, never from a JSON body field.
6. Only the current buyer should process a transaction callback. The Bits catalog products must have Broadcast disabled for personal cosmetics.
7. Test only with Bits products marked In Development and an extension testing/hosted-testing version. Twitch documents that these test redemptions do not deduct Bits.

## Data handling

The database stores a keyed HMAC of the Twitch numeric user ID rather than the raw ID, plus transaction ID, SKU, and purchased skin IDs. No Twitch password, access token, extension secret, or payment details are stored. A transaction ID is unique, so replays cannot grant the same purchase again. The module checks the signed Extension JWT and receipt, then cross-checks the transaction, buyer, SKU, product domain, Bits cost, and `broadcast=false` against Twitch Helix using a server-side app access token.

## Current limitations

- `bits_store.py` contains the isolated verification/storage functions only.
- It is deliberately not imported by `server.py` yet. The live API remains unchanged.
- The receipt parser and Helix cross-check must be validated against a real Twitch development transaction before this module is connected to routes.
- No purchase UI has been added to the front end.
- No product catalog entries have been created.

import base64
import os
import time
import unittest
from unittest.mock import patch

import jwt

import bits_store


EXTENSION_ID = "test-extension-123"
VIEWER_ID = "987654321"
CHANNEL_ID = "123456789"
SHARED_SECRET = b"unit-test-twitch-extension-secret"
HMAC_SECRET = "unit-test-hmac-secret-with-at-least-32-bytes"


class BitsStoreVerificationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                "TWITCH_EXT_SECRET": base64.b64encode(SHARED_SECRET).decode("ascii"),
                "TWITCH_EXTENSION_ID": EXTENSION_ID,
                "TWITCH_CLIENT_ID": EXTENSION_ID,
                "TWITCH_ALLOW_SANDBOX": "true",
                "ENTITLEMENT_HMAC_SECRET": HMAC_SECRET,
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def make_jwt(self, claims):
        return jwt.encode(claims, SHARED_SECRET, algorithm="HS256")

    def viewer_claims(self, **overrides):
        claims = {
            "exp": int(time.time()) + 600,
            "role": "viewer",
            "channel_id": CHANNEL_ID,
            "user_id": VIEWER_ID,
            "opaque_user_id": "U-viewer-test-id",
            "is_unlinked": "false",
        }
        claims.update(overrides)
        return claims

    def make_receipt(self, **data_overrides):
        data = {
            "domainID": f"twitch.ext{EXTENSION_ID}",
            "transactionId": "tx-test-001",
            "userId": VIEWER_ID,
        }
        data.update(data_overrides)
        return self.make_jwt(
            {
                "topic": "bits_transaction_receipt",
                "exp": int(time.time()) + 600,
                "data": data,
            }
        )

    def make_transaction(self, **product_overrides):
        product = {
            "domain": f"twitch.ext.{EXTENSION_ID}",
            "sku": "skin_divine",
            "cost": {"type": "bits", "amount": 100},
            "inDevelopment": True,
            "broadcast": False,
        }
        product.update(product_overrides)
        return {
            "id": "tx-test-001",
            "broadcaster_id": CHANNEL_ID,
            "user_id": VIEWER_ID,
            "product_type": "BITS_IN_EXTENSION",
            "product_data": product,
        }

    def test_viewer_identity_is_derived_from_signed_jwt(self):
        token = self.make_jwt(self.viewer_claims())
        viewer = bits_store.verify_extension_viewer_token(token)
        self.assertEqual(viewer["twitch_user_id"], VIEWER_ID)
        self.assertEqual(viewer["channel_id"], CHANNEL_ID)

    def test_anonymous_or_unlinked_viewer_is_rejected(self):
        token = self.make_jwt(
            self.viewer_claims(
                user_id="",
                opaque_user_id="A-anonymous-session",
            )
        )
        with self.assertRaises(bits_store.BitsVerificationError):
            bits_store.verify_extension_viewer_token(token)

    def test_explicitly_unlinked_viewer_is_rejected(self):
        for value in ('true', True):
            with self.subTest(value=value):
                token = self.make_jwt(self.viewer_claims(is_unlinked=value))
                with self.assertRaises(bits_store.BitsVerificationError):
                    bits_store.verify_extension_viewer_token(token)

    def test_missing_unlinked_status_is_rejected(self):
        claims = self.viewer_claims()
        claims.pop('is_unlinked')
        token = self.make_jwt(claims)
        with self.assertRaises(bits_store.BitsVerificationError):
            bits_store.verify_extension_viewer_token(token)

    def test_invalid_unlinked_status_is_rejected(self):
        for value in ('unknown', None, 1):
            with self.subTest(value=value):
                token = self.make_jwt(self.viewer_claims(is_unlinked=value))
                with self.assertRaises(bits_store.BitsVerificationError):
                    bits_store.verify_extension_viewer_token(token)

    def test_boolean_false_unlinked_status_is_accepted(self):
        token = self.make_jwt(self.viewer_claims(is_unlinked=False))
        viewer = bits_store.verify_extension_viewer_token(token)
        self.assertEqual(viewer['twitch_user_id'], VIEWER_ID)

    def test_valid_individual_skin_receipt_is_verified_against_helix(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        with patch.object(
            bits_store,
            "_get_authoritative_transaction",
            return_value=self.make_transaction(),
        ):
            verified = bits_store.verify_bits_receipt(
                self.make_receipt(),
                "tx-test-001",
                viewer,
                f"twitch.ext{EXTENSION_ID}",
            )

        self.assertEqual(verified["sku"], "skin_divine")
        self.assertEqual(verified["skins"], ("divine",))
        self.assertEqual(verified["twitch_user_id"], VIEWER_ID)

    def test_bundle_receipt_grants_all_nine_themes(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        tx = self.make_transaction(sku='skin_bundle_all', cost={'type': 'bits', 'amount': 700})
        with patch.object(bits_store, "_get_authoritative_transaction", return_value=tx):
            verified = bits_store.verify_bits_receipt(
                self.make_receipt(),
                "tx-test-001",
                viewer,
                f"twitch.ext{EXTENSION_ID}",
            )
        self.assertEqual(
            verified["skins"],
            ('divine', 'abyss', 'frost', 'dragon', 'amethyst', 'verdant', 'storm', 'astral', 'christmas'),
        )

    def test_wrong_receipt_buyer_is_rejected_before_helix(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        with patch.object(bits_store, "_get_authoritative_transaction") as helix:
            with self.assertRaises(bits_store.BitsVerificationError):
                bits_store.verify_bits_receipt(
                    self.make_receipt(userId="111222333"),
                    "tx-test-001",
                    viewer,
                    f"twitch.ext{EXTENSION_ID}",
                )
            helix.assert_not_called()

    def test_wrong_callback_domain_is_rejected(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        with self.assertRaises(bits_store.BitsVerificationError):
            bits_store.verify_bits_receipt(
                self.make_receipt(),
                "tx-test-001",
                viewer,
                "twitch.ext-another-extension",
            )

    def test_broadcast_product_is_rejected(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        tx = self.make_transaction(broadcast=True)
        with patch.object(bits_store, "_get_authoritative_transaction", return_value=tx):
            with self.assertRaises(bits_store.BitsVerificationError):
                bits_store.verify_bits_receipt(
                    self.make_receipt(),
                    "tx-test-001",
                    viewer,
                    f"twitch.ext{EXTENSION_ID}",
                )

    def test_unknown_sku_is_rejected(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        tx = self.make_transaction(sku="unknown_theme")
        with patch.object(bits_store, "_get_authoritative_transaction", return_value=tx):
            with self.assertRaises(bits_store.BitsVerificationError):
                bits_store.verify_bits_receipt(
                    self.make_receipt(),
                    "tx-test-001",
                    viewer,
                    f"twitch.ext{EXTENSION_ID}",
                )

    def test_helix_buyer_and_channel_must_match_jwt(self):
        viewer = bits_store.verify_extension_viewer_token(
            self.make_jwt(self.viewer_claims())
        )
        tx = self.make_transaction()
        tx["broadcaster_id"] = "999999999"
        with patch.object(bits_store, "_get_authoritative_transaction", return_value=tx):
            with self.assertRaises(bits_store.BitsVerificationError):
                bits_store.verify_bits_receipt(
                    self.make_receipt(),
                    "tx-test-001",
                    viewer,
                    f"twitch.ext{EXTENSION_ID}",
                )

    def test_hmac_viewer_key_is_stable_and_not_the_raw_user_id(self):
        key_a = bits_store._viewer_storage_key(VIEWER_ID)
        key_b = bits_store._viewer_storage_key(VIEWER_ID)
        key_other = bits_store._viewer_storage_key("111222333")
        self.assertEqual(key_a, key_b)
        self.assertNotEqual(key_a, VIEWER_ID)
        self.assertNotEqual(key_a, key_other)


if __name__ == "__main__":
    unittest.main()

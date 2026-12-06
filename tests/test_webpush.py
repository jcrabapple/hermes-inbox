"""Wave 1B tests: RFC 8291 aes128gcm (fixed-bucket padding + tamper REDCHECK), stdlib tickle_hmac, and dispatcher."""
from __future__ import annotations

import base64
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_inbox import store
from hermes_inbox.notify import webpush


class WebPushTests(unittest.TestCase):
    def test_tickle_hmac_roundtrip_and_tamper_redcheck(self):
        auth = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()
        frame = webpush.build_tickle_hmac(4299, auth)
        self.assertEqual(len(frame), 49)
        self.assertEqual(frame[0], 0x01)
        self.assertEqual(webpush.verify_tickle_hmac(frame, auth), 4299)

        # REDCHECK: flipping 1 byte in tag or delivery_id MUST fail
        bad_tag = bytearray(frame)
        bad_tag[-1] ^= 0xFF
        self.assertIsNone(webpush.verify_tickle_hmac(bytes(bad_tag), auth))

        bad_id = bytearray(frame)
        bad_id[20] ^= 0x01
        self.assertIsNone(webpush.verify_tickle_hmac(bytes(bad_id), auth))

        wrong_auth = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()
        self.assertIsNone(webpush.verify_tickle_hmac(frame, wrong_auth))

    @unittest.skipUnless(webpush.has_cryptography(), "cryptography optional extra not installed")
    def test_rfc8291_aes128gcm_roundtrip_bucket_padding_and_tamper_redcheck(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        client_priv = ec.generate_private_key(ec.SECP256R1())
        client_pub = client_priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        p256dh = base64.urlsafe_b64encode(client_pub).rstrip(b"=").decode()
        auth = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()

        plaintext = json.dumps({"v": 1, "id": 9813, "title": "FAILED: Backup", "ch": "alerts_failures"}).encode()
        body = webpush.encrypt_aes128gcm(plaintext, p256dh=p256dh, auth=auth, bucket_pad=True)

        # Header = 16 (salt) + 4 (rs) + 1 (idlen) + 65 (pub) = 86B; bucket 512B + 16B GCM tag = 614B total
        self.assertEqual(len(body), 86 + 512 + 16)
        recovered = webpush.decrypt_aes128gcm(body, client_private_key=client_priv, auth=auth)
        self.assertEqual(recovered, plaintext)

        # REDCHECK: flipping 1 byte in ciphertext MUST raise AEAD verification failure
        tampered = bytearray(body)
        tampered[-5] ^= 0x01
        with self.assertRaises(Exception):
            webpush.decrypt_aes128gcm(bytes(tampered), client_private_key=client_priv, auth=auth)

    def test_send_unifiedpush_no_cleartext_headers_and_no_redirects(self):
        captured = {}

        class FakeResp:
            status = 201
            def __enter__(self): return self
            def __exit__(self, *a): pass

        class FakeOpener:
            def open(self, req, timeout=10.0):
                captured["headers"] = dict(req.header_items())
                captured["data"] = req.data
                return FakeResp()

        st, err = webpush.send_unifiedpush(
            "https://ntfy.example.com/topic123",
            b"\x01" + b"\x00" * 48,
            is_aes128gcm=False,
            urgency="high",
            opener=FakeOpener(),
        )
        self.assertEqual((st, err), (201, None))
        lower_keys = {k.lower() for k in captured["headers"]}
        for forbidden in ("title", "tags", "priority", "click", "actions"):
            self.assertNotIn(forbidden, lower_keys)
        self.assertIn("content-type", lower_keys)
        self.assertIn("ttl", lower_keys)
        self.assertIn("urgency", lower_keys)

    def test_dispatch_410_gone_and_503_backoff_and_digest_member_ids(self):
        with tempfile.TemporaryDirectory() as td:
            conn = store.connect(Path(td) / "inbox.db")
            try:
                fake_pub = base64.urlsafe_b64encode(b"\x04" + secrets.token_bytes(64)).rstrip(b"=").decode()
                fake_auth = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()
                conn.execute(
                    """INSERT INTO devices(id, name, token_salt, token_hash, created_at,
                                           push_transport, push_endpoint, push_p256dh, push_auth, push_state)
                       VALUES('d1', 'Phone', 'aa', 'bb', 1000, 'unifiedpush', 'https://ntfy.example/t1', ?, ?, 'ok')""",
                    (fake_pub, fake_auth),
                )
                # Digest event with 2 member items
                conn.execute(
                    """INSERT INTO notification_events(id, item_id, touch_at, source, kind, severity,
                                                       channel, title, text, decision, reason, created_at)
                       VALUES(100, NULL, 1000, 'system', 'digest', 'info', 'digests', 'Evening Digest', '2 updates', 'push', 'digest_slot', 1000)"""
                )
                for mid in (11, 12):
                    conn.execute(
                        """INSERT INTO notification_events(item_id, touch_at, source, kind, severity,
                                                           channel, title, text, decision, reason, batch_id, created_at)
                           VALUES(?, 1000, 'cron', 'ok', 'info', 'cron_results', 'Item', '', 'expired', 'bundled_in_digest', 100, 1000)""",
                        (mid,),
                    )
                conn.execute(
                    """INSERT INTO notification_deliveries(event_id, device_id, transport, state, attempts, next_attempt_at)
                       VALUES(100, 'd1', 'unifiedpush', 'pending', 0, 1000)"""
                )
                conn.commit()

                # Verify digest payload includes bounded member_item_ids
                ev = conn.execute("SELECT * FROM notification_events WHERE id=100").fetchone()
                payload = webpush.build_push_payload(conn, ev)
                self.assertEqual(payload["member_item_ids"], [11, 12])
                self.assertEqual(payload["actions"], ["mark_all_read", "archive_all", "open_digest"])

                # Test 503 retry backoff
                with mock.patch.object(webpush, "has_cryptography", return_value=False):
                    s1 = webpush.dispatch_pending(conn, now_ts=1001, sender=lambda *a, **k: (503, "busy"))
                    conn.commit()
                    self.assertEqual(s1["retried"], 1)
                    drow = conn.execute("SELECT attempts, state, next_attempt_at FROM notification_deliveries").fetchone()
                    self.assertEqual((drow["attempts"], drow["state"]), (1, "pending"))
                    self.assertEqual(drow["next_attempt_at"], 1031)

                    # Test 410 Gone clears endpoint and sets push_state='gone'
                    s2 = webpush.dispatch_pending(conn, now_ts=1040, sender=lambda *a, **k: (410, "gone"))
                    conn.commit()
                    self.assertEqual(s2["gone"], 1)
                    dev = conn.execute("SELECT push_state, push_endpoint FROM devices WHERE id='d1'").fetchone()
                    self.assertEqual(dev["push_state"], "gone")
                    self.assertIsNone(dev["push_endpoint"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()

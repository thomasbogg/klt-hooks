"""Revolut webhook signatures (21 November 2026, klt-web's SECURITY_AUDIT_NOV2026.md): a good signature
inside the time window passes, a replay or a forged signature does not, and forged calls email at most
once an hour. Run with: python -m unittest test_revolut"""
import hashlib
import hmac
import unittest
from unittest.mock import patch

import revolut

SECRET = 'wsk_test_secret'
NOW = 1_800_000_000.0


def signed(body: bytes, sent_at: float, secret: str = SECRET) -> dict:
    timestamp = str(int(sent_at * 1000))
    digest = hmac.new(secret.encode(), f'v1.{timestamp}.{body.decode()}'.encode(), hashlib.sha256).hexdigest()
    return {'Revolut-Request-Timestamp': timestamp, 'Revolut-Signature': f'v1={digest}'}


class SignatureTests(unittest.TestCase):
    def setUp(self):
        revolut._last_invalid_alert.update(at=0.0, held_back=0)
        patcher = patch.object(revolut, 'contact_self')
        self.contact_self = patcher.start()
        self.addCleanup(patcher.stop)

    def verify(self, headers, body=b'{"event":"ORDER_COMPLETED"}', now=NOW):
        return revolut.verify_revolut_payload_signature(headers, body, SECRET, now=now)

    def test_a_fresh_signed_call_passes(self):
        body = b'{"event":"ORDER_COMPLETED"}'
        self.assertTrue(self.verify(signed(body, NOW - 30), body))

    def test_a_replay_outside_five_minutes_is_refused(self):
        body = b'{"event":"ORDER_COMPLETED"}'
        self.assertFalse(self.verify(signed(body, NOW - 6 * 60), body))
        self.assertFalse(self.verify(signed(body, NOW + 6 * 60), body))
        self.contact_self.assert_not_called()

    def test_one_of_several_signatures_matching_is_enough(self):
        body = b'{}'
        headers = signed(body, NOW)
        headers['Revolut-Signature'] = 'v1=deadbeef,' + headers['Revolut-Signature']
        self.assertTrue(self.verify(headers, body))

    def test_a_forged_signature_is_refused_and_emails_once_an_hour(self):
        body = b'{}'
        for minute in range(5):
            self.assertFalse(self.verify(signed(body, NOW, secret='wrong'), body, now=NOW + minute * 60))
        self.assertEqual(self.contact_self.call_count, 1)
        self.verify(signed(body, NOW, secret='wrong'), body, now=NOW + 3700)
        self.assertEqual(self.contact_self.call_count, 2)
        self.assertIn('4 more came in', self.contact_self.call_args.kwargs['body'])

    def test_missing_headers_are_refused_quietly(self):
        self.assertFalse(self.verify({}))
        self.contact_self.assert_not_called()


if __name__ == '__main__':
    unittest.main()

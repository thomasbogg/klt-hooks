"""The WhatsApp webhook (main.py::whatsapp_webhook, whatsapp.py): Meta's signature, the events read out
of a delivery, and the route. The database writes are stood in for.

    python -m unittest test_whatsapp
"""
import hashlib
import hmac
import json
import unittest
from unittest import mock

import whatsapp

SECRET = 'app-secret'


def _signed(body: dict):
    raw = json.dumps(body).encode()
    return raw, 'sha256=' + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()


def _delivery(statuses=(), messages=()):
    return {'object': 'whatsapp_business_account', 'entry': [{'id': '111', 'changes': [{'field': 'messages', 'value': {
        'messaging_product': 'whatsapp', 'metadata': {'phone_number_id': '222'},
        'statuses': list(statuses), 'messages': list(messages),
    }}]}]}


class SignatureTests(unittest.TestCase):
    def test_only_metas_signature_with_our_secret_passes(self):
        raw, header = _signed({'a': 1})
        self.assertTrue(whatsapp.signature_is_valid(raw, header, SECRET))
        self.assertFalse(whatsapp.signature_is_valid(raw + b' ', header, SECRET))
        self.assertFalse(whatsapp.signature_is_valid(raw, header, 'other'))
        self.assertFalse(whatsapp.signature_is_valid(raw, '', SECRET))
        self.assertFalse(whatsapp.signature_is_valid(raw, header, ''))


class ReadEventsTests(unittest.TestCase):
    def test_statuses_and_their_errors(self):
        statuses, stops = whatsapp.read_events(_delivery(statuses=[
            {'id': 'wamid.A', 'status': 'delivered', 'timestamp': '1763251200'},
            {'id': 'wamid.B', 'status': 'failed', 'timestamp': '1763251200',
             'errors': [{'code': 131026, 'title': 'Message undeliverable', 'error_data': {'details': 'Not on WhatsApp'}}]},
            {'id': 'wamid.C', 'status': 'deleted'},
        ]))
        self.assertEqual([(s['wamid'], s['status']) for s in statuses], [('wamid.A', 'delivered'), ('wamid.B', 'failed')])
        self.assertEqual(statuses[1]['error'], '131026 Message undeliverable: Not on WhatsApp')
        self.assertEqual(stops, [])

    def test_the_stop_button_and_a_reply_of_stop_are_stops(self):
        _, stops = whatsapp.read_events(_delivery(messages=[
            {'from': '351912345678', 'type': 'button', 'button': {'payload': 'STOP', 'text': 'Stop reminders'}},
            {'from': '447700900123', 'type': 'text', 'text': {'body': ' Stop '}},
            {'from': '33612345678', 'type': 'text', 'text': {'body': 'Please stop by at 5?'}},
            {'from': '61498127381', 'type': 'button', 'button': {'payload': 'other', 'text': 'Check-in details'}},
        ]))
        self.assertEqual(stops, ['+351912345678', '+447700900123'])

    def test_other_fields_and_rubbish_are_ignored(self):
        self.assertEqual(whatsapp.read_events({'entry': [{'changes': [{'field': 'history', 'value': {}}]}]}), ([], []))
        self.assertEqual(whatsapp.read_events({}), ([], []))


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def setUp(self):
        patches = [
            mock.patch.object(self.main, 'META_APP_SECRET', SECRET),
            mock.patch.object(self.main, 'META_WEBHOOK_VERIFY_TOKEN', 'verify-me'),
            mock.patch.object(self.main, 'record_statuses', return_value=1),
            mock.patch.object(self.main, 'record_stops'),
            mock.patch.object(self.main, '_contact_self_for_error'),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.client = self.main.app.test_client()

    def test_meta_checking_the_address_gets_its_challenge_back(self):
        ok = self.client.get('/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=verify-me&hub.challenge=42')
        self.assertEqual((ok.status_code, ok.data), (200, b'42'))
        wrong = self.client.get('/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=guess&hub.challenge=42')
        self.assertEqual(wrong.status_code, 403)

    def test_a_signed_delivery_is_recorded(self):
        raw, header = _signed(_delivery(
            statuses=[{'id': 'wamid.A', 'status': 'read', 'timestamp': '1763251200'}],
            messages=[{'from': '351912345678', 'type': 'button', 'button': {'payload': 'STOP'}}],
        ))
        response = self.client.post('/whatsapp/webhook', data=raw, headers={'X-Hub-Signature-256': header}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.main.record_statuses.call_args.args[0][0]['wamid'], 'wamid.A')
        self.main.record_stops.assert_called_once_with(['+351912345678'])

    def test_an_unsigned_delivery_is_refused_and_nothing_recorded(self):
        raw, _ = _signed(_delivery(messages=[{'from': '351912345678', 'type': 'text', 'text': {'body': 'stop'}}]))
        response = self.client.post('/whatsapp/webhook', data=raw, headers={'X-Hub-Signature-256': 'sha256=00'}, content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.main.record_stops.assert_not_called()
        self.main._contact_self_for_error.assert_not_called()

    def test_a_failure_while_recording_asks_meta_to_send_it_again(self):
        self.main.record_statuses.side_effect = RuntimeError('database down')
        raw, header = _signed(_delivery(statuses=[{'id': 'wamid.A', 'status': 'sent', 'timestamp': '1'}]))
        response = self.client.post('/whatsapp/webhook', data=raw, headers={'X-Hub-Signature-256': header}, content_type='application/json')
        self.assertEqual(response.status_code, 500)
        self.main._contact_self_for_error.assert_called_once()


if __name__ == '__main__':
    unittest.main()

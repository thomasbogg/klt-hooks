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

    def test_a_typed_stop_counts_in_portuguese_and_french_only_as_the_whole_reply(self):
        def stops(body):
            return whatsapp.read_events(_delivery(messages=[{'from': '351912345678', 'type': 'text', 'text': {'body': body}}]))[1]

        for body in ('STOP!', 'Parar', 'parar.', 'Pare', 'Parar lembretes', 'Arrêter', 'arreter', 'ARRÊTER !', 'arre\u0302ter', 'Arrêtez.', 'Arrêter les  rappels'):
            with self.subTest(body=body):
                self.assertEqual(stops(body), ['+351912345678'])
        for body in ('', '!', None, 'Onde posso parar o carro?', 'O elevador vai parar?', "Le bus va s'arrêter où ?", 'Para', 'Arrêt'):
            with self.subTest(body=body):
                self.assertEqual(stops(body), [])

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
            mock.patch.object(self.main, 'record_chats', return_value=0),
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
            messages=[{'from': '351912345678', 'id': 'wamid.S', 'type': 'button', 'button': {'payload': 'STOP'}}],
        ))
        response = self.client.post('/whatsapp/webhook', data=raw, headers={'X-Hub-Signature-256': header}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.main.record_statuses.call_args.args[0][0]['wamid'], 'wamid.A')
        self.main.record_stops.assert_called_once_with(['+351912345678'])
        self.assertEqual(self.main.record_chats.call_args.args[0][0]['phone'], '+351912345678')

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

    def test_the_failure_email_never_carries_the_messages(self):
        self.main.record_chats.side_effect = RuntimeError('value too long: "see you at 4"')
        raw, header = _signed(_delivery(messages=[{'from': '351912345678', 'id': 'wamid.B', 'type': 'text', 'text': {'body': 'see you at 4'}}]))
        response = self.client.post('/whatsapp/webhook', data=raw, headers={'X-Hub-Signature-256': header}, content_type='application/json')
        self.assertEqual(response.status_code, 500)
        sent = repr(self.main._contact_self_for_error.call_args)
        self.assertNotIn('see you at 4', sent)
        self.assertNotIn('351912345678', sent)


class ReadChatsTests(unittest.TestCase):
    def test_their_messages_and_our_replies_from_the_app(self):
        payload = _delivery(messages=[
            {'from': '351912345678', 'id': 'wamid.1', 'timestamp': '1796600000', 'type': 'text', 'text': {'body': 'Hello!'}},
            {'from': '351912345678', 'id': 'wamid.2', 'timestamp': '1796600001', 'type': 'image', 'image': {'caption': 'The door'}},
            {'from': '351912345678', 'id': 'wamid.3', 'timestamp': '1796600002', 'type': 'audio', 'audio': {}},
        ])
        payload['entry'][0]['changes'].append({'field': 'smb_message_echoes', 'value': {'message_echoes': [
            {'from': '351935769935', 'to': '351912345678', 'id': 'wamid.4', 'timestamp': '1796600003', 'type': 'text', 'text': {'body': 'Hi!'}},
        ]}})
        chats = whatsapp.read_chats(payload)
        self.assertEqual([(c['phone'], c['direction'], c['kind'], c['text'], c['wamid']) for c in chats], [
            ('+351912345678', 'in', 'text', 'Hello!', 'wamid.1'),
            ('+351912345678', 'in', 'image', 'The door', 'wamid.2'),
            ('+351912345678', 'in', 'audio', '', 'wamid.3'),
            ('+351912345678', 'out', 'text', 'Hi!', 'wamid.4'),
        ])
        self.assertEqual(chats[0]['at'].year, 2026)

    def test_statuses_other_fields_and_rubbish_are_not_chats(self):
        self.assertEqual(whatsapp.read_chats(_delivery(statuses=[{'id': 'wamid.A', 'status': 'read', 'timestamp': '1'}])), [])
        self.assertEqual(whatsapp.read_chats(_delivery(messages=[{'from': 'x', 'id': 'w', 'type': 'text'}, {'from': '351', 'type': 'text'}])), [])
        self.assertEqual(whatsapp.read_chats({'entry': [{'changes': [{'field': 'history', 'value': {}}]}]}), [])
        self.assertEqual(whatsapp.read_chats({}), [])


class NormalisedPhoneTests(unittest.TestCase):
    """postgres_whatsapp.normalised_phone, klt-web's guests/whatsapp.py::normalised_phone copied."""
    def test_as_klt_web_reads_a_number(self):
        from postgres_whatsapp import normalised_phone
        self.assertEqual(normalised_phone('+351 912 345 678'), '+351912345678')
        self.assertEqual(normalised_phone('00351-912-345-678'), '+351912345678')
        self.assertEqual(normalised_phone('tel:+44 (0)7700 900123'), '+447700900123')
        self.assertEqual(normalised_phone('912 345 678'), '')
        self.assertEqual(normalised_phone(None), '')


if __name__ == '__main__':
    unittest.main()


class DecideTests(unittest.TestCase):
    """postgres_whatsapp.decide: which messages klt-web gets (klt-web's whatsapp_replies.py)."""
    def test_a_guests_messages_are_always_kept(self):
        from postgres_whatsapp import decide
        for direction in ('in', 'out'):
            self.assertEqual(decide(direction, guest=True, known=True, talking=False), (True, False))

    def test_a_new_number_is_kept_and_a_known_one_dropped(self):
        from postgres_whatsapp import decide
        self.assertEqual(decide('in', guest=False, known=False, talking=False), (True, False))
        self.assertEqual(decide('in', guest=False, known=True, talking=True), (False, False))

    def test_thomas_writing_first_makes_a_number_known(self):
        from postgres_whatsapp import decide
        self.assertEqual(decide('out', guest=False, known=False, talking=False), (False, True))
        self.assertEqual(decide('out', guest=False, known=False, talking=True), (True, False))

    def test_the_hash_is_klt_webs(self):
        from postgres_whatsapp import number_hash
        self.assertEqual(number_hash('+351912345678'), hashlib.sha256(b'+351912345678').hexdigest())

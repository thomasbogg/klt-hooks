"""The Revolut Business webhook waking klt-web's bank transfer matching (klt-web's BANK_TRANSFER_PLAN.md,
9 December 2026): money coming in nudges it, klt-web's own payouts and anything else do not.
Run with: python -m unittest test_business_transfers"""
import json
import unittest
from unittest.mock import patch

import main


class BusinessTransferNudgeTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()
        for name in ('verify_revolut_payload_signature',):
            patcher = patch.object(main, name, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.nudge = self._patch('nudge_bank_transfer_matching')
        self.paid = self._patch('mark_transfer_paid', return_value=True)
        self.contact_self = self._patch('_contact_self_for_error')

    def _patch(self, name, **kwargs):
        patcher = patch.object(main, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def post(self, payload):
        return self.client.post('/revolut/business-transfer-callback', data=json.dumps(payload))

    def test_an_incoming_payment_wakes_the_matching(self):
        response = self.post({'event': 'TransactionCreated', 'data': {'id': 't1', 'type': 'topup', 'state': 'completed'}})
        self.assertEqual(response.status_code, 204)
        self.nudge.assert_called_once()
        self.paid.assert_not_called()

    def test_a_new_transaction_that_is_not_money_in_does_nothing(self):
        self.post({'event': 'TransactionCreated', 'data': {'id': 't1', 'type': 'transfer', 'state': 'pending', 'request_id': 'payout-ABC'}})
        self.nudge.assert_not_called()
        self.paid.assert_not_called()

    def test_an_incoming_payment_completing_later_wakes_the_matching(self):
        self.post({'event': 'TransactionStateChanged', 'data': {'id': 't1', 'new_state': 'completed', 'old_state': 'pending'}})
        self.nudge.assert_called_once()
        self.paid.assert_not_called()

    def test_our_own_payout_completing_is_recorded_not_nudged(self):
        self.post({'event': 'TransactionStateChanged', 'data': {'id': 't1', 'new_state': 'completed', 'request_id': 'payout-ABC'}})
        self.nudge.assert_not_called()
        self.paid.assert_called_once_with('t1')
        self.contact_self.assert_not_called()


if __name__ == '__main__':
    unittest.main()

"""Tests for refunds answered without a status (19.0.1.6.3).

On production (2026-10-21) RaiAccept answered a refund POST with a
transactionId but no status, and the refund turned SUCCESS three
seconds later. Odoo marked it failed, so the payment still looked
refundable and a second refund was sent (the gateway rejected it).
An unknown status is now pending and settled by the cron, and a refund
that would exceed the payment together with refunds in flight is never
sent. The gateway is mocked; refunds go through Odoo's `_refund`.
"""

from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from .common import RaiffeisenProcessingMixin

PROVIDER = "odoo.addons.payment_raiffeisen.models.payment_provider.PaymentProvider"


@tagged("post_install", "-at_install")
class TestRefundStatus(RaiffeisenProcessingMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.env["payment.provider"].create({
            "name": "Raiffeisen Test",
            "code": "raiffeisen",
            "is_live": False,
            "raiffeisen_sandbox_username": "u",
            "raiffeisen_sandbox_password": "p",
        })
        cls.rsd = cls.env.ref("base.RSD")
        cls.rsd.active = True
        cls.partner = cls.env["res.partner"].create({"name": "Buyer"})
        # Odoo 20: payment methods are provider-specific.
        cls.card = cls.env["payment.method"].create(
            {"name": "Card", "code": "card", "provider_id": cls.provider.id})

    def _paid_tx(self, reference):
        source = self.env["payment.transaction"].create({
            "provider_id": self.provider.id,
            "payment_method_id": self.card.id,
            "reference": reference,
            "amount": 496.0,
            "currency_id": self.rsd.id,
            "partner_id": self.partner.id,
            "raiffeisen_order_id": "ORD-1",
            "raiffeisen_tx_id": "TX-PURCHASE",
            "raiffeisen_gateway_currency": "RSD",
            "raiffeisen_currency_rate": 1.0,
        })
        self._safe(source)._set_done()
        return source

    @staticmethod
    def _ok(tx_id, amount):
        """A refund POST answer that states a success and what was refunded."""
        return {"transactionId": tx_id, "status": "SUCCESS",
                "transactionAmount": amount, "transactionCurrency": "RSD"}

    @staticmethod
    def _listed(status, tx_id="TX-REFUND", amount=496.0):
        return [{"transactionId": tx_id, "transactionType": "REFUND",
                 "status": status, "transactionAmount": amount,
                 "transactionCurrency": "RSD"}]

    def _refund(self, source, response, amount=None, listing=None):
        # Before each POST the gateway's refunds of the order are listed.
        with patch(PROVIDER + "._raiffeisen_get_order_transactions",
                   return_value=listing or []), \
                patch(PROVIDER + "._raiffeisen_refund", return_value=response) as post:
            refund = source._refund(amount)
        self._run_processing()
        return refund, post

    def _cron(self, listing):
        with patch(PROVIDER + "._raiffeisen_get_order_status", return_value={"status": "PAID"}), \
                patch(PROVIDER + "._raiffeisen_get_order_transactions", return_value=listing):
            self.env["payment.transaction"]._cron_raiffeisen_sync_pending_refunds()
            self._run_processing()

    def test_missing_status_is_pending_not_failed(self):
        refund, _post = self._refund(self._paid_tx("RF-1"), {"transactionId": "TX-REFUND"})
        self.assertEqual(refund.state, "pending",
                         "A refund the gateway is still processing must not be marked failed.")
        self.assertEqual(refund.raiffeisen_tx_id, "TX-REFUND")

    def test_cron_settles_pending_refund(self):
        refund, _post = self._refund(self._paid_tx("RF-2"), {"transactionId": "TX-REFUND"})
        self._cron(self._listed("PENDING"))
        self.assertEqual(refund.state, "pending")
        self._cron(self._listed("SUCCESS"))
        self.assertEqual(refund.state, "done")

    def test_sent_refund_whose_answer_was_lost_is_settled(self):
        source = self._paid_tx("RF-7")
        tx_model = type(source)
        with patch(PROVIDER + "._raiffeisen_get_order_transactions", return_value=[]), \
                patch(PROVIDER + "._raiffeisen_refund", return_value={"transactionId": "TX-REFUND"}), \
                patch.object(tx_model, "_process", autospec=True, side_effect=Exception("boom")):
            refund = source._refund()
            self._run_processing()
        self.assertEqual(refund.state, "draft")
        self.assertTrue(refund.payment_data_ids.errored)
        self._cron(self._listed("SUCCESS"))
        self.assertEqual(refund.state, "done",
                         "The bank refunded it; Odoo must not keep showing nothing refunded.")

    def test_cron_marks_rejected_refund_error(self):
        refund, _post = self._refund(self._paid_tx("RF-3"), {"transactionId": "TX-REFUND"})
        self._cron(self._listed("FAILED"))
        self.assertEqual(refund.state, "error")

    def test_explicit_status_in_response_is_used(self):
        source = self._paid_tx("RF-4")
        done, _post = self._refund(source, self._ok("TX-A", 100), 100.0)
        failed, _post = self._refund(source, {"transactionId": "TX-B", "status": "FAILED"}, 100.0)
        self.assertEqual((done.state, failed.state), ("done", "error"))

    def test_second_refund_not_sent_while_first_in_flight(self):
        source = self._paid_tx("RF-5")
        first, _post = self._refund(source, {"transactionId": "TX-REFUND"})
        second, post = self._refund(source, {"transactionId": "TX-2", "status": "SUCCESS"})
        post.assert_not_called()
        self.assertEqual(second.state, "error")
        self.assertIn("still being processed", second.state_message)
        self.assertEqual(first.state, "pending")

    def test_partial_refunds_up_to_the_amount_are_sent(self):
        source = self._paid_tx("RF-6")
        self._refund(source, {"transactionId": "TX-1"}, 200.0)
        second, post = self._refund(source, self._ok("TX-2", 296), 296.0)
        post.assert_called_once()
        self.assertEqual(second.state, "done")
        third, post = self._refund(source, {"transactionId": "TX-3", "status": "SUCCESS"}, 1.0)
        post.assert_not_called()
        self.assertEqual(third.state, "error")

    # ── 20.0.1.7.1: refund safety ────────────────────────────────────

    def test_poll_checks_transaction_amount_and_holds_mismatch(self):
        """The list carries transactionAmount: a short refund is not done."""
        source = self._paid_tx("RF-8")
        refund, _post = self._refund(source, {"transactionId": "TX-REFUND"})
        listing = self._listed("SUCCESS")
        listing[0]["transactionAmount"] = 296.0
        self._cron(listing)
        self.assertEqual(refund.state, "pending", "a mismatching refund must not be done")
        self.assertTrue(refund.raiffeisen_needs_review)
        self.assertIn("mismatch", refund.state_message)
        # Settled by a person only: later answers and crons leave it alone.
        self._cron(self._listed("SUCCESS"))
        self.assertEqual(refund.state, "pending")

    def test_poll_holds_currency_mismatch(self):
        refund, _post = self._refund(self._paid_tx("RF-9"), {"transactionId": "TX-REFUND"})
        listing = self._listed("SUCCESS")
        listing[0]["transactionCurrency"] = "EUR"
        self._cron(listing)
        self.assertEqual(refund.state, "pending")
        self.assertTrue(refund.raiffeisen_needs_review)

    def test_matching_transaction_amount_is_done(self):
        refund, _post = self._refund(self._paid_tx("RF-10"), {"transactionId": "TX-REFUND"})
        self._cron(self._listed("SUCCESS"))
        self.assertEqual(refund.state, "done")
        self.assertFalse(refund.raiffeisen_needs_review)

    def test_post_answer_mismatch_blocks_another_refund(self):
        """A mismatch used to become `error`, which made the payment look
        refundable again: the next refund went out. Now it stays held."""
        source = self._paid_tx("RF-11")
        first, _post = self._refund(
            source, {"transactionId": "TX-1", "status": "SUCCESS", "amount": 100})
        self.assertEqual(first.state, "pending")
        self.assertTrue(first.raiffeisen_needs_review)
        second, post = self._refund(source, self._ok("TX-2", 100), 100.0)
        post.assert_not_called()
        self.assertEqual(second.state, "error")
        self.assertIn("held for manual review", second.state_message)

    def test_held_partial_refund_blocks_further_partial_refunds(self):
        """The cap alone would let a second partial refund through."""
        source = self._paid_tx("RF-15")
        first, _post = self._refund(source, {"transactionId": "TX-1", "status": "SUCCESS",
                                             "transactionAmount": 300, "transactionCurrency": "RSD"},
                                    100.0)
        self.assertTrue(first.raiffeisen_needs_review)
        second, post = self._refund(source, self._ok("TX-2", 100), 100.0,
                                    listing=self._listed("SUCCESS", tx_id="TX-1"))
        post.assert_not_called()
        self.assertEqual(second.state, "error")

    def test_errored_refund_the_bank_paid_blocks_resend(self):
        """Before 20.0.1.7.1 a mismatch set `error` although the bank paid:
        Odoo no longer counts that money, the bank does."""
        source = self._paid_tx("RF-16")
        old = source._create_child_transaction(source.amount, is_refund=True)
        self._safe(old).write({"raiffeisen_tx_id": "TX-OLD", "raiffeisen_order_id": "ORD-1"})
        self._safe(old)._set_error("Refund amount mismatch (old version)")
        refund, post = self._refund(source, self._ok("TX-NEW", 496),
                                    listing=self._listed("SUCCESS", tx_id="TX-OLD"))
        post.assert_not_called()
        self.assertEqual(refund.state, "error")
        self.assertIn("TX-OLD", refund.state_message)

    def test_success_answer_without_amount_waits_for_the_list(self):
        """A done refund is never asked about again: no unverified success."""
        refund, _post = self._refund(self._paid_tx("RF-17"),
                                     {"transactionId": "TX-REFUND", "status": "SUCCESS"})
        self.assertEqual(refund.state, "pending")
        self._cron(self._listed("SUCCESS"))
        self.assertEqual(refund.state, "done")

    def test_list_success_without_amount_is_held(self):
        refund, _post = self._refund(self._paid_tx("RF-18"), {"transactionId": "TX-REFUND"})
        listing = self._listed("SUCCESS")
        del listing[0]["transactionAmount"]
        self._cron(listing)
        self.assertEqual(refund.state, "pending")
        self.assertTrue(refund.raiffeisen_needs_review)

    def test_done_legacy_refund_the_bank_paid_differently_is_held(self):
        """Done before 20.0.1.7.1 (amount never checked): it stays done - its
        payment is booked - but it is flagged and blocks further refunds."""
        source = self._paid_tx("RF-20")
        old = source._create_child_transaction(100.0, is_refund=True)
        self._safe(old).write({"raiffeisen_tx_id": "TX-OLD", "raiffeisen_order_id": "ORD-1"})
        self._safe(old)._set_done()
        refund, post = self._refund(source, self._ok("TX-NEW", 100), 100.0,
                                    listing=self._listed("SUCCESS", tx_id="TX-OLD", amount=300))
        post.assert_not_called()
        self.assertEqual(refund.state, "error")
        self.assertEqual(old.state, "done")
        self.assertTrue(old.raiffeisen_needs_review)
        again, post = self._refund(source, self._ok("TX-AGAIN", 100), 100.0)
        post.assert_not_called()
        self.assertIn("held for manual review", again.state_message)

    def test_unknown_gateway_refund_blocks_resend(self):
        """A POST that succeeded but whose recording was rolled back leaves a
        refund on the gateway that Odoo does not know: never send again."""
        source = self._paid_tx("RF-12")
        orphan = self._listed("SUCCESS", tx_id="TX-ORPHAN")
        refund, post = self._refund(source, {"transactionId": "TX-NEW", "status": "SUCCESS"},
                                    listing=orphan)
        post.assert_not_called()
        self.assertEqual(refund.state, "error")
        self.assertIn("TX-ORPHAN", refund.state_message)

    def test_failed_or_known_gateway_refunds_do_not_block(self):
        source = self._paid_tx("RF-13")
        first, _post = self._refund(source, self._ok("TX-1", 100), 100.0)
        self.assertEqual(first.state, "done")
        listing = (self._listed("SUCCESS", tx_id="TX-1", amount=100)
                   + self._listed("FAILED", tx_id="TX-REJECTED"))
        second, post = self._refund(source, self._ok("TX-2", 100), 100.0, listing=listing)
        post.assert_called_once()
        self.assertEqual(second.state, "done")

    def test_pending_sibling_the_bank_paid_differently_blocks_and_is_held(self):
        """Pending, unverified (success answer without amount), and the list
        already shows another amount: the cap would be wrong, nothing is sent."""
        source = self._paid_tx("RF-19")
        first, _post = self._refund(source, {"transactionId": "TX-1", "status": "SUCCESS"}, 100.0)
        self.assertEqual(first.state, "pending")
        second, post = self._refund(source, self._ok("TX-2", 100), 100.0,
                                    listing=self._listed("SUCCESS", tx_id="TX-1", amount=300))
        post.assert_not_called()
        self.assertEqual(second.state, "error")
        self.assertTrue(first.raiffeisen_needs_review, "the sibling is held for review")
        self.assertEqual(first.state, "pending")

    def test_unreadable_gateway_list_sends_nothing(self):
        source = self._paid_tx("RF-14")
        with patch(PROVIDER + "._raiffeisen_get_order_transactions",
                   side_effect=Exception("gateway down")), \
                patch(PROVIDER + "._raiffeisen_refund") as post:
            refund = source._refund()
        self._run_processing()
        post.assert_not_called()
        self.assertEqual(refund.state, "error")
        self.assertIn("could not be checked", refund.state_message)

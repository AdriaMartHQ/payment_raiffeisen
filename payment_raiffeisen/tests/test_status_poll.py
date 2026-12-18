"""Tests for the status poll of unfinished card payments (19.0.1.6.4).

RaiAccept did not POST the webhook for the first production payment
(2026-10-21); only the customer's return arrived. A customer closing the
tab after 3-D Secure would have left a charged card on a draft
transaction. The cron now asks the gateway about it. In Odoo 20 it
queues a payload that the payment processing cron applies with the
transaction locked, then post-processes once. The gateway is mocked;
nothing goes out.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from .common import RaiffeisenProcessingMixin

PROVIDER = "odoo.addons.payment_raiffeisen.models.payment_provider.PaymentProvider"

# Shape of the real production payloads (values made up).
PURCHASE = {"transactionId": "TX-PURCHASE", "transactionType": "PURCHASE",
            "status": "SUCCESS", "transactionAmount": 496,
            "transactionCurrency": "RSD"}


def order(status):
    return {"status": status, "invoice": {"amount": 496, "currency": "RSD"}}


class _Gateway:
    """Patch the RaiAccept order queries and count `_post_process` calls."""

    def __init__(self, env, status=None, error=None):
        self.status, self.error = status, error
        self.model_cls = type(env["payment.transaction"])
        self.post_processed = []

    def __enter__(self):
        get = {"side_effect": self.error} if self.error else {"return_value": order(self.status)}
        self.get_order = patch(PROVIDER + "._raiffeisen_get_order_status", **get)
        self.get_txs = patch(PROVIDER + "._raiffeisen_get_order_transactions",
                             return_value=[PURCHASE])
        original = self.model_cls._post_process
        calls = self.post_processed

        def counting(tx_self):
            calls.extend(tx_self.ids)
            return original(tx_self)

        self.post = patch.object(self.model_cls, "_post_process", counting)
        self.order_mock = self.get_order.__enter__()
        self.get_txs.__enter__()
        self.post.__enter__()
        return self

    def __exit__(self, *exc):
        self.post.__exit__(*exc)
        self.get_txs.__exit__(*exc)
        self.get_order.__exit__(*exc)


@tagged("post_install", "-at_install")
class TestStatusPoll(RaiffeisenProcessingMixin, TransactionCase):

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

    def _tx(self, reference, age=timedelta(minutes=10), **values):
        tx = self.env["payment.transaction"].create({
            "provider_id": self.provider.id,
            "payment_method_id": self.card.id,
            "reference": reference,
            "amount": 496.0,
            "currency_id": self.rsd.id,
            "partner_id": self.partner.id,
            "operation": "online_redirect",
            "raiffeisen_order_id": "ORD-" + reference,
            "raiffeisen_gateway_currency": "RSD",
            "raiffeisen_currency_rate": 1.0,
            **values,
        })
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE payment_transaction SET create_date = %s WHERE id = %s",
            [fields.Datetime.now() - age, tx.id],
        )
        tx.invalidate_recordset()
        return tx

    def _cron(self, status=None, error=None):
        """One poll run, then the payment processing cron it wakes."""
        with _Gateway(self.env, status, error) as gateway:
            self.env["payment.transaction"]._cron_raiffeisen_sync_pending_payments()
            self._run_processing()
        return gateway

    def test_success_is_settled_and_post_processed_once(self):
        tx = self._tx("POLL-1")
        gateway = self._cron("PAID")
        self.assertEqual(tx.state, "done")
        self.assertTrue(tx.is_post_processed)
        self.assertEqual(tx.raiffeisen_tx_id, "TX-PURCHASE",
                         "The purchase id is needed for refunds.")
        self.assertEqual(gateway.post_processed, [tx.id])
        self.assertFalse(tx.payment_data_ids, "The queued poll was consumed.")
        again = self._cron("PAID")
        again.order_mock.assert_not_called()
        self.assertEqual(again.post_processed, [])

    def test_pending_or_unknown_status_changes_nothing(self):
        draft = self._tx("POLL-2")
        pending = self._tx("POLL-3")
        self._safe(pending)._set_pending()
        self._safe(pending).is_post_processed = True
        for status in ("PENDING", "SOMETHING_NEW", ""):
            gateway = self._cron(status)
            self.assertEqual((draft.state, pending.state), ("draft", "pending"),
                             f"Status {status!r} is not final.")
            self.assertFalse(draft.raiffeisen_tx_id)
            self.assertFalse(draft.state_message)
        self.assertEqual(gateway.order_mock.call_count, 2, "Asked again on the next run.")

    def test_failed_query_changes_nothing(self):
        tx = self._tx("POLL-4")
        self._cron(error=Exception("gateway down"))
        self.assertEqual(tx.state, "draft",
                         "A draft must not turn pending: Odoo would mail the customer.")
        self.assertFalse(tx.payment_data_ids.filtered("errored"),
                         "A failed query is retried by the next poll, not parked as errored.")

    def test_failed_and_canceled_payments(self):
        failed = self._tx("POLL-5")
        self._cron("FAILED")
        self.assertEqual(failed.state, "error")
        canceled = self._tx("POLL-6")
        self._cron("CANCELED")
        self.assertEqual(canceled.state, "cancel")

    def test_settled_payment_not_asked_again(self):
        tx = self._tx("POLL-7")
        self._safe(tx)._set_done()
        self._safe(tx).is_post_processed = True
        gateway = self._cron("PAID")
        gateway.order_mock.assert_not_called()
        self.assertEqual(gateway.post_processed, [])

    def test_out_of_window_and_other_transactions_ignored(self):
        too_old = self._tx("POLL-8", age=timedelta(hours=49))
        too_new = self._tx("POLL-9", age=timedelta(minutes=2))
        no_order = self._tx("POLL-10", raiffeisen_order_id=False)
        paid = self._tx("POLL-11")
        self._safe(paid)._set_done()
        refund = paid._create_child_transaction(paid.amount, is_refund=True)
        self._safe(refund).raiffeisen_order_id = paid.raiffeisen_order_id
        gateway = self._cron("PAID")
        gateway.order_mock.assert_not_called()
        self.assertEqual(
            (too_old | too_new | no_order | refund).mapped("state"),
            ["draft", "draft", "draft", "draft"],
        )

    def test_one_failing_payment_does_not_stop_the_others(self):
        first = self._tx("POLL-12")
        second = self._tx("POLL-13")
        with patch.object(type(first), "_process", autospec=True,
                          side_effect=[Exception("boom"), None]) as process:
            self._cron("PAID")
        self.assertEqual(process.call_count, 2)
        self.assertEqual((first.state, second.state), ("draft", "draft"))
        self.assertTrue(first.payment_data_ids.errored, "Parked for a look, as Odoo does.")
        # An errored payload does not stop the poll from asking again.
        gateway = self._cron("PAID")
        self.assertEqual((first.state, second.state), ("done", "done"))
        self.assertEqual(sorted(gateway.post_processed), sorted((first | second).ids))

    def test_queued_already_is_not_queued_twice(self):
        tx = self._tx("POLL-14")
        with _Gateway(self.env, "PAID"):
            self.env["payment.transaction"]._cron_raiffeisen_sync_pending_payments()
            self.env["payment.transaction"]._cron_raiffeisen_sync_pending_payments()
        self.assertEqual(len(tx.payment_data_ids), 1)

    def test_webhook_and_poll_for_one_payment_settle_it_once(self):
        """The webhook and the poll used to race on the row; Odoo 20
        applies queued payloads one by one with the row locked."""
        tx = self._tx("POLL-15")
        tx._record({"orderIdentification": tx.raiffeisen_order_id,
                    "merchantOrderReference": tx.reference, "status": "PAID"})
        # Queued directly: the poll itself skips a payment with data waiting.
        tx._raiffeisen_queue({"raiffeisen_poll": True})
        with _Gateway(self.env, "PAID") as gateway:
            self._run_processing()
        self.assertEqual(tx.state, "done")
        self.assertFalse(tx.payment_data_ids)
        self.assertEqual(gateway.post_processed, [tx.id], "Post-processed once.")

    def test_return_of_unpaid_payment_is_pending(self):
        """Outside the poll, a non-final status still means pending (as in 19)."""
        tx = self._tx("POLL-16")
        tx._record({"ref": tx.reference})
        with _Gateway(self.env, "PENDING"):
            self._run_processing()
        self.assertEqual(tx.state, "pending")

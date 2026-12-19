import logging
from urllib.parse import urlparse, parse_qsl, urlunparse

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)

# RaiAccept status → Odoo transaction state
_STATUS_MAP = {
    "PENDING": "pending",
    "SUCCESS": "done",
    "PAID": "done",
    "FAILED": "error",
    "CANCELED": "cancel",
    "ABANDONED": "error",
}
# Gateway statuses of a transaction that moved no money.
_GATEWAY_FAILED = ("FAILED", "CANCELED", "ABANDONED")


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    raiffeisen_order_id = fields.Char(
        string="RaiAccept Order ID",
        readonly=True,
    )
    raiffeisen_tx_id = fields.Char(
        string="RaiAccept Transaction ID",
        readonly=True,
    )
    raiffeisen_gateway_currency = fields.Char(
        string="Gateway Currency (snapshot)",
        readonly=True,
        help="Currency used at checkout time, snapshotted from provider.",
    )
    raiffeisen_currency_rate = fields.Float(
        string="Currency Rate (snapshot)",
        readonly=True,
        digits=(12, 6),
        help="Exchange rate at checkout time, snapshotted from provider.",
    )
    raiffeisen_needs_review = fields.Boolean(
        string="Needs manual review",
        readonly=True,
        copy=False,
        help="The bank answered a refund with another amount or currency "
             "than requested. The refund stays pending - it blocks further "
             "refunds and the shipment of the order - until a person has "
             "checked it with the bank and settled it by hand.",
    )

    # ── FIX #1: Use _get_specific_rendering_values (not processing) ──

    def _get_specific_rendering_values(self, processing_values):
        """Override of payment to return Raiffeisen-specific rendering values.

        Creates the RaiAccept order and returns the redirect URL.
        This is the correct hook for redirect-based providers in Odoo 19.

        Note: self.ensure_one() from `_get_processing_values`
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != "raiffeisen":
            return res

        try:
            # Snapshot provider config at checkout time
            provider = self.provider_id
            self.raiffeisen_gateway_currency = (
                provider.raiffeisen_gateway_currency or "RSD"
            )
            self.raiffeisen_currency_rate = (
                provider.raiffeisen_currency_rate or 1.0
            )

            redirect_url = provider._raiffeisen_create_order_and_checkout(self)
        except ValidationError as error:
            self._set_error(str(error))
            return {}

        # The redirect_form template uses <form method="get">, which
        # causes browsers to strip any query string on the action URL
        # and rebuild it from the form's hidden inputs. Split the
        # RaiAccept redirect URL so the query params are passed as
        # url_params (they become <input type="hidden"> fields) and
        # the action URL is just the path.
        parsed = urlparse(redirect_url)
        api_url = urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, "", "", "")
        )
        url_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        return {"api_url": api_url, "url_params": url_params}

    # ── Reference extraction ─────────────────────────────────────────

    @api.model
    def _extract_reference(self, provider_code, payment_data):
        """Extract the transaction reference from payment data."""
        if provider_code != "raiffeisen":
            return super()._extract_reference(provider_code, payment_data)

        # Return redirect: ref in query params
        ref = payment_data.get("ref")
        if ref:
            return ref

        # Webhook: resolve by transactionId FIRST (critical for refunds,
        # since refund child tx shares the same orderIdentification/
        # merchantOrderReference as the parent payment tx)
        tx_id = payment_data.get("transactionId")
        if tx_id:
            tx = self.search(
                [("raiffeisen_tx_id", "=", tx_id)], limit=1
            )
            if tx:
                return tx.reference

        # Then try merchantOrderReference (unique per payment)
        ref = payment_data.get("merchantOrderReference")
        if ref:
            return ref

        # Fallback: look up by gateway orderIdentification
        order_id = payment_data.get("orderIdentification")
        if order_id:
            tx = self.search(
                [("raiffeisen_order_id", "=", order_id)], limit=1
            )
            if tx:
                return tx.reference

        return super()._extract_reference(provider_code, payment_data)

    # ── FIX #3: Amount validation — return None to skip base check ───

    def _extract_amount_data(self, payment_data):
        """Override of payment to skip base amount validation.

        Return None → Odoo skips amount validation. We do authoritative
        amount verification in _apply_updates by querying the gateway.
        """
        if self.provider_code != "raiffeisen":
            return super()._extract_amount_data(payment_data)
        return None

    # ── Apply gateway status updates ─────────────────────────────────

    def _raiffeisen_gateway_transactions(self, order_data):
        """Transactions of this order on the gateway.

        Taken from the order payload when the gateway includes them,
        otherwise fetched from GET /orders/{id}/transactions (RaiAccept
        leaves them out of GET /orders/{id}).
        """
        txs = order_data.get("transactions")
        if txs is None:
            # Kept apart from the order query: a failure here must not
            # turn an order the gateway reports PAID into pending.
            try:
                txs = self.provider_id._raiffeisen_get_order_transactions(
                    self.raiffeisen_order_id
                )
            except Exception:
                _logger.warning(
                    "Raiffeisen: could not list transactions of order %s",
                    self.raiffeisen_order_id,
                    exc_info=True,
                )
                txs = []
        return txs or []

    def _raiffeisen_successful_purchase_id(self):
        """transactionId of the order's successful PURCHASE, or "".

        For payments recorded before 19.0.1.6.2, which never stored it.
        """
        self.ensure_one()
        txs = self._raiffeisen_gateway_transactions({})
        purchase = next(
            (t for t in txs
             if t.get("transactionType") == "PURCHASE"
             and t.get("status") in ("SUCCESS", "PAID")),
            None,
        )
        return (purchase or {}).get("transactionId") or ""

    def _apply_updates(self, payment_data):
        """Process the RaiAccept payment response and update state.

        FIX #3 continued: We verify amount/currency against the
        gateway response here, since we skipped base amount validation.

        Odoo 20 runs this from the payment processing cron, with the
        transaction (and its source) locked, for every payload passed
        to `_record`. Two payloads are our own:

        - `raiffeisen_poll`: queued by the status poll. A status that is
          not final, or a failed query, leaves the transaction as it is:
          a draft must not turn pending, Odoo then mails the customer.
        - `raiffeisen_refund_response`: the answer to the refund POST,
          queued by `_send_refund_request`.
        """
        super()._apply_updates(payment_data)
        if self.provider_code != "raiffeisen":
            return

        poll = bool(payment_data.get("raiffeisen_poll"))
        gateway_status = "PENDING"
        new_tx_id = None  # a poll stores it only with a final status
        if not self.raiffeisen_order_id:
            if not poll:
                self._set_pending()
            return

        # Refund child transactions: handle async status updates
        # without re-querying the parent order's invoice amount
        is_refund = bool(self.source_transaction_id)
        if is_refund and self.raiffeisen_needs_review:
            return  # settled by a person, never by a later bank answer
        refund_response = payment_data.get("raiffeisen_refund_response")
        if is_refund and isinstance(refund_response, dict):
            self._raiffeisen_apply_refund_response(refund_response)
            return

        # Query the gateway authoritatively
        try:
            order_data = self.provider_id._raiffeisen_get_order_status(
                self.raiffeisen_order_id
            )

            if is_refund:
                # For refund callbacks, find our specific transaction
                # by raiffeisen_tx_id in the order's transaction list
                txs = self._raiffeisen_gateway_transactions(order_data)
                refund_tx = next(
                    (t for t in txs
                     if t.get("transactionId") == self.raiffeisen_tx_id),
                    None,
                )
                if refund_tx:
                    gateway_status = refund_tx.get("status", "PENDING")
                    # Before a refund is done, the bank must have refunded
                    # what we asked for. The transaction list carries
                    # transactionAmount and transactionCurrency (not
                    # "amount"/"currency"); here they are required.
                    if _STATUS_MAP.get(gateway_status) == "done":
                        problem = self._raiffeisen_refund_mismatch(
                            refund_tx.get("transactionAmount"),
                            refund_tx.get("transactionCurrency"),
                            required=True,
                        )
                        if problem:
                            self._raiffeisen_flag_review(problem)
                            return
                else:
                    # Our tx not in list yet; stay pending
                    gateway_status = "PENDING"
            else:
                gateway_status = order_data.get("status", "PENDING")

                # Extract transaction ID — prefer successful PURCHASE
                txs = self._raiffeisen_gateway_transactions(order_data)
                if txs and not self.raiffeisen_tx_id:
                    # First: successful PURCHASE
                    purchase_tx = next(
                        (t for t in txs
                         if t.get("transactionType") == "PURCHASE"
                         and t.get("status") in ("SUCCESS", "PAID")),
                        None,
                    )
                    # Fallback: any PURCHASE, then first tx
                    if not purchase_tx:
                        purchase_tx = next(
                            (t for t in txs
                             if t.get("transactionType") == "PURCHASE"),
                            txs[0],
                        )
                    new_tx_id = purchase_tx.get("transactionId")
                    if not poll:
                        self.raiffeisen_tx_id = new_tx_id

                # Authoritative amount/currency verification
                # using snapshotted values from checkout time
                invoice = order_data.get("invoice", {})
                gw_amount_cents = invoice.get("amount")
                gw_currency = invoice.get("currency")
                if gw_amount_cents is not None and gw_currency:
                    rate = self.raiffeisen_currency_rate or 1.0
                    factor = self.provider_id._raiffeisen_minor_unit_factor(
                        gw_currency
                    )
                    expected_cents = int(
                        round(self.amount * rate * factor)
                    )
                    expected_currency = (
                        self.raiffeisen_gateway_currency or "RSD"
                    )
                    if gw_currency != expected_currency:
                        self._set_error(
                            state_message=_(
                                "Currency mismatch: gateway returned "
                                "%s, expected %s.",
                                gw_currency, expected_currency,
                            )
                        )
                        return
                    # Allow 1 cent tolerance for rounding
                    if abs(gw_amount_cents - expected_cents) > 1:
                        self._set_error(
                            state_message=_(
                                "Amount mismatch: gateway returned "
                                "%s, expected %s (in minor units).",
                                gw_amount_cents, expected_cents,
                            )
                        )
                        return

        except Exception:
            _logger.warning(
                "Raiffeisen: could not query order %s status",
                self.raiffeisen_order_id,
                exc_info=True,
            )
            # Do NOT fall back to unverified notification data.
            if not poll:
                self._set_pending()
            return

        # Map gateway status to Odoo state
        odoo_state = _STATUS_MAP.get(gateway_status, "pending")
        if poll and odoo_state == "pending":
            return  # asked again on the next run
        if poll and new_tx_id:
            self.raiffeisen_tx_id = new_tx_id

        # Set provider reference for backend display
        # Refund children use their unique tx_id for traceability
        if is_refund:
            self.provider_reference = self.raiffeisen_tx_id or ""
        else:
            self.provider_reference = (
                self.raiffeisen_order_id or self.raiffeisen_tx_id or ""
            )

        if odoo_state == "done":
            self._set_done()
        elif odoo_state == "cancel":
            self._set_canceled(
                state_message=_(
                    "Payment was canceled on Raiffeisen gateway."
                )
            )
        elif odoo_state == "error":
            self._set_error(
                state_message=_(
                    "Payment failed on Raiffeisen gateway (%s).",
                    gateway_status,
                )
            )
        else:
            self._set_pending()

    # ── FIX #4: Refund — close the state machine via _process ────────

    def _send_refund_request(self):
        """Override of payment to send a refund request to RaiAccept.

        In Odoo 19, this is called on the CHILD refund transaction.
        Gateway IDs come from the source (parent) transaction.
        After API call, we process the response to close the state machine.
        """
        if self.provider_code != "raiffeisen":
            return super()._send_refund_request()

        source_tx = self.source_transaction_id
        if not source_tx:
            raise ValidationError(
                _("Cannot refund: no source transaction found.")
            )

        # Odoo only counts refunds that are done, so a refund still in
        # flight leaves the full amount refundable. Serialize refunds of
        # one payment and refuse what would exceed it. The lock is taken
        # with a real UPDATE: under REPEATABLE READ a second refund that
        # waited on it then fails with a serialization error and Odoo
        # retries it on a fresh snapshot that sees the first refund (a
        # SELECT ... FOR UPDATE would let it go on with its old snapshot).
        self.env.cr.execute(
            "UPDATE payment_transaction SET write_date = write_date"
            " WHERE id = %s",
            [source_tx.id],
        )
        source_tx.invalidate_recordset(["child_transaction_ids"])
        held = source_tx.child_transaction_ids.filtered(
            lambda t: t != self and t.raiffeisen_needs_review
        )
        if held:
            # Its pending amount is not what the bank moved: the cap
            # below cannot be trusted until a person has settled it.
            raise ValidationError(_(
                "Cannot refund: refund %s of this payment is held for manual "
                "review (the bank answered another amount). Settle it first.",
                ", ".join(held.mapped("reference")),
            ))
        other_refunds = source_tx.child_transaction_ids.filtered(
            lambda t: t != self and t.operation == "refund"
            and t.state in ("draft", "pending", "authorized", "done")
        )
        committed = abs(sum(other_refunds.mapped("amount")))
        if source_tx.currency_id.compare_amounts(
            committed + abs(self.amount), source_tx.amount
        ) > 0:
            raise ValidationError(_(
                "Cannot refund %(amount)s: %(committed)s of %(total)s is "
                "already refunded or still being processed by the bank.",
                amount=abs(self.amount), committed=committed,
                total=source_tx.amount,
            ))

        order_id = source_tx.raiffeisen_order_id
        if order_id and not source_tx.raiffeisen_tx_id:
            # Backfill of a gateway id the payment should have had; the
            # source row is locked above and the value never changes.
            source_tx.with_context(payment_safe_write=True).write({
                "raiffeisen_tx_id": source_tx._raiffeisen_successful_purchase_id(),
            })
        tx_id = source_tx.raiffeisen_tx_id
        if not order_id or not tx_id:
            raise ValidationError(
                _("Cannot refund: missing Raiffeisen order or "
                  "transaction ID on the original payment.")
            )

        # Use snapshotted rate/currency from the source transaction
        rate = source_tx.raiffeisen_currency_rate or 1.0
        currency = source_tx.raiffeisen_gateway_currency or "RSD"
        # self.amount is negative for refunds; use abs
        factor = self.provider_id._raiffeisen_minor_unit_factor(currency)
        amount_cents = int(round(abs(self.amount) * rate * factor))

        # The refund POST carries no idempotency key. When it succeeded but
        # what follows failed, the refund record was rolled back while the
        # bank still pays it out, and a retry would refund the money twice.
        # Such a refund shows on the gateway with an id that no refund in
        # Odoo holds: then nothing is sent until a person has reconciled.
        self._raiffeisen_check_no_unknown_refunds(source_tx, order_id)

        # Send refund to RaiAccept
        provider = self.provider_id
        resp = provider._raiffeisen_refund(
            order_id, tx_id, amount_cents, currency
        )

        # Store IDs. The refund transaction was just created by `_refund`:
        # no other flow writes it (same as Odoo's own providers).
        refund_tx_id = resp.get("transactionId", "")
        self.with_context(payment_safe_write=True).write({
            "raiffeisen_order_id": order_id,
            "raiffeisen_tx_id": refund_tx_id,
            "raiffeisen_gateway_currency": currency,
            "raiffeisen_currency_rate": rate,
            "provider_reference": refund_tx_id,
        })

        # The state is set by the processing cron from the response.
        self._record({
            "reference": self.reference,
            "raiffeisen_refund_response": resp,
        })

    def _raiffeisen_apply_refund_response(self, resp):
        """Set the refund's state from the answer to the refund POST.

        RaiAccept can answer without a status while it is still
        processing (seen on production 2026-10-21: no status, SUCCESS
        three seconds later). An unknown status is pending, never a
        failure; the cron reads the final one from the gateway.

        A success is taken from the answer only when it states the
        refunded amount and currency and they match; otherwise the
        refund stays pending and the cron settles it from the gateway's
        transaction list, which always carries them (a done refund is
        never asked about again).
        """
        refund_status = resp.get("status") or ""
        odoo_state = _STATUS_MAP.get(refund_status, "pending")
        if odoo_state not in ("error", "cancel"):
            gw_amount = resp.get("transactionAmount", resp.get("amount"))
            gw_currency = resp.get("transactionCurrency", resp.get("currency"))
            problem = self._raiffeisen_refund_mismatch(gw_amount, gw_currency)
            if problem:
                self._raiffeisen_flag_review(problem)
                return
            if gw_amount is None or not gw_currency:
                odoo_state = "pending"

        if odoo_state == "done":
            self._set_done()
        elif odoo_state in ("error", "cancel"):
            self._set_error(
                state_message=_(
                    "Refund failed on Raiffeisen gateway (%s).",
                    refund_status,
                )
            )
        else:
            # Settled later by _cron_raiffeisen_sync_pending_refunds
            self._set_pending()

    # ── Refund safety (20.0.1.7.1) ───────────────────────────────────

    def _raiffeisen_refund_mismatch(self, gw_amount, gw_currency, required=False):
        """Why the bank's refund differs from this refund, or "".

        Amounts are compared in the gateway's minor unit, the unit the
        refund POST sends and the order invoice uses (RSD: whole dinars;
        EUR: cents, by the same rule - not confirmed for refunds with the
        bank yet, so an EUR refund the bank reports in euros is held for
        review instead of being trusted). A missing amount or currency is
        a problem only when `required` (the transaction list); the POST
        answer may come without them.
        """
        self.ensure_one()
        currency = self.raiffeisen_gateway_currency or "RSD"
        if required and (gw_amount is None or not gw_currency):
            return _("The bank reports the refund as done without its "
                     "amount or currency.")
        if gw_currency and gw_currency != currency:
            return _(
                "Refund currency mismatch: the bank reports %(got)s, "
                "%(expected)s was requested.",
                got=gw_currency, expected=currency,
            )
        if gw_amount is None:
            return ""
        rate = self.raiffeisen_currency_rate or 1.0
        factor = self.provider_id._raiffeisen_minor_unit_factor(currency)
        expected = int(round(abs(self.amount) * rate * factor))
        try:
            got = float(gw_amount)
        except (TypeError, ValueError):
            got = None
        if got is None or abs(got - expected) > 1:
            return _(
                "Refund amount mismatch: the bank reports %(got)s, "
                "%(expected)s was requested (minor units).",
                got=gw_amount, expected=expected,
            )
        return ""

    def _raiffeisen_flag_review(self, problem):
        """Hold a refund the bank answered differently: pending, flagged.

        Not `error`: an errored refund no longer counts as money on its
        way back, so the payment would look refundable again and Refund &
        Cancel could send a second refund, and the shipment guard would
        let the goods go. Pending keeps both blocked. Runs inside the
        payment processing: nothing here may raise.

        A refund already `done` stays done (Odoo allows no way back, and
        its payment is booked): only one done before 20.0.1.7.1, when the
        amount was never checked, can get here. The flag still blocks
        every further refund of the payment, and the to-do asks a person
        to correct the booking.
        """
        self.ensure_one()
        message = _("%s Held for manual review: check the refund with the "
                    "bank and settle it by hand.", problem)
        _logger.error("Raiffeisen refund %s: %s", self.reference, problem)
        # Safe write: called from the processing cron (this transaction
        # locked) or from `_send_refund_request` of a sibling, which holds
        # the lock on the source row that the processing cron takes too.
        safe = self.with_context(payment_safe_write=True)
        safe._set_pending(state_message=message)
        safe.write({
            "raiffeisen_needs_review": True,
            "state_message": message,
        })
        source = self.source_transaction_id.sudo()
        # sale is not a dependency of this module
        orders = source.sale_order_ids if "sale_order_ids" in source._fields else []
        for order in orders:
            try:
                with self.env.cr.savepoint():
                    order.message_post(body=message)
                    order.activity_schedule(
                        "mail.mail_activity_data_todo",
                        summary=_("Card refund needs manual review"),
                        note=message,
                        user_id=(order.user_id or self.env.ref(
                            "base.user_admin", raise_if_not_found=False
                        ) or self.env.user).id,
                    )
            except Exception:  # noqa: BLE001 - see docstring
                _logger.exception(
                    "Raiffeisen: could not notify %s about refund %s",
                    order.name, self.reference,
                )

    def _raiffeisen_check_no_unknown_refunds(self, source_tx, order_id):
        """Refuse to send while the gateway holds a refund Odoo does not know.

        A refund the bank did not fail counts as moved money. It must
        match a refund recorded in Odoo by its gateway id, and that refund
        must not be errored or canceled: Odoo then no longer counts it as
        refunded (e.g. an amount mismatch before 20.0.1.7.1 was set to
        error while the bank paid it). A refund the bank failed moved no
        money and is ignored. When the list cannot be read, nothing is
        sent either: the check is what stands between a retry and a
        second payout.
        """
        try:
            txs = self.provider_id._raiffeisen_get_order_transactions(order_id)
        except Exception as error:  # noqa: BLE001 - becomes a refusal
            raise ValidationError(_(
                "Cannot refund now: the existing refunds of this payment "
                "could not be checked with the bank (%s). Try again later.",
                error,
            )) from error
        recorded = {
            t.raiffeisen_tx_id: t
            for t in source_tx.child_transaction_ids
            if t != self and t.raiffeisen_tx_id
        }
        unknown, held = [], self.browse()
        for gw_tx in txs:
            status = (gw_tx.get("status") or "").upper()
            if ("REFUND" not in (gw_tx.get("transactionType") or "").upper()
                    or status in _GATEWAY_FAILED):
                continue
            child = recorded.get(gw_tx.get("transactionId"))
            if not child or child.state in ("error", "cancel"):
                unknown.append(gw_tx.get("transactionId") or "?")
                continue
            # A recorded refund still counts with the amount Odoo asked
            # for: the cap above is only right if the bank moved that.
            problem = child._raiffeisen_refund_mismatch(
                gw_tx.get("transactionAmount"),
                gw_tx.get("transactionCurrency"),
                required=_STATUS_MAP.get(status) == "done",
            )
            if problem:
                child._raiffeisen_flag_review(problem)  # kept: _refund does not roll back
                held |= child
        if held:
            raise ValidationError(_(
                "Not sent: the bank's record of refund %s differs from Odoo's; "
                "it is now held for manual review. Settle it first.",
                ", ".join(held.mapped("reference")),
            ))
        if unknown:
            raise ValidationError(_(
                "Not sent: the bank has refund(s) %(ids)s for this payment "
                "that Odoo does not count as refunded (not recorded, or "
                "marked failed). Check them with the bank and record them "
                "before refunding again.",
                ids=", ".join(unknown),
            ))

    # ── Scheduled status queries ─────────────────────────────────────
    #
    # Odoo 20 settles a transaction only from payloads passed to
    # `_record`: the payment processing cron locks the transaction (and
    # its source), applies the payload and post-processes it once. The
    # crons below therefore only queue a payload; the gateway is asked
    # in `_apply_updates`. A transaction that still has a payload
    # waiting is skipped, so a slow processing run is never flooded; a
    # payload parked as errored (left for a look, as Odoo does) does not
    # stop the next run from asking again.

    def _raiffeisen_queue(self, payload):
        """Queue `payload` for each transaction and wake the processing cron."""
        if not self:
            return
        self.env["payment.data"].create([
            {"transaction_id": tx.id, "payload": dict(payload, reference=tx.reference)}
            for tx in self
        ])
        self.env.ref("payment.processing_cron")._trigger()

    @api.model
    def _cron_raiffeisen_sync_pending_refunds(self):
        """Settle refunds left pending: RaiAccept sends no webhook for
        them, so their status is read from the gateway.

        A refund still in draft but with a gateway transaction id was
        sent to the bank while the answer was never applied (its queued
        payload failed and was parked as errored): it is asked about
        too, or the money would be back with the customer while Odoo
        still shows nothing refunded."""
        refunds = self.search([
            ("provider_code", "=", "raiffeisen"),
            ("operation", "=", "refund"),
            ("raiffeisen_needs_review", "=", False),
            "|",
            ("state", "=", "pending"),
            "&", ("state", "=", "draft"), ("raiffeisen_tx_id", "!=", False),
            ("payment_data_ids", "not any", [("errored", "=", False)]),
            ("create_date", ">=", fields.Datetime.subtract(
                fields.Datetime.now(), days=7)),
        ])
        refunds._raiffeisen_queue({})

    # ── Status poll for unfinished payments (19.0.1.6.4) ─────────────

    @api.model
    def _cron_raiffeisen_sync_pending_payments(self, limit=100):
        """Settle card payments the gateway never reported back.

        RaiAccept does not always POST the webhook (production
        2026-10-21: only the browser return arrived). A customer who
        closes the tab after 3-D Secure leaves a charged card and a
        draft transaction, so the order is never confirmed and nothing
        downstream (invoice, fiscal receipt) runs. Each run asks the
        gateway about sale payments between 5 minutes and 48 hours old.

        The payments are queued with `raiffeisen_poll`, which makes
        `_apply_updates` leave a payment untouched while the gateway
        gives no final status: a draft must not turn pending here, Odoo
        then marks the quotation sent and mails the customer. A webhook
        or return settling the same payment meanwhile is applied in
        order by the processing cron; the poll then finds it settled.
        """
        now = fields.Datetime.now()
        txs = self.search([
            ("provider_code", "=", "raiffeisen"),
            ("operation", "not in", ("refund", "validation")),
            ("source_transaction_id", "=", False),
            ("state", "in", ("draft", "pending")),
            ("raiffeisen_order_id", "!=", False),
            ("payment_data_ids", "not any", [("errored", "=", False)]),
            ("create_date", "<=", fields.Datetime.subtract(now, minutes=5)),
            ("create_date", ">=", fields.Datetime.subtract(now, hours=48)),
        ], order="id", limit=limit)
        txs._raiffeisen_queue({"raiffeisen_poll": True})

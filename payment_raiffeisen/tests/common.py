from contextlib import nullcontext

from odoo.tools import mute_logger


class RaiffeisenProcessingMixin:
    """Odoo 20 settles transactions from queued payment data, in the
    payment processing cron. Tests run that cron on the test cursor,
    the way Odoo's own payment tests do."""

    @mute_logger("odoo.addons.base.models.ir_cron")
    def _run_processing(self):
        with nullcontext() if self._registry_patched else self.registry_test_mode():
            self.env(su=True).ref("payment.processing_cron").method_direct_trigger()
        self.env.invalidate_all()

    @staticmethod
    def _safe(records):
        """Direct writes are refused unless flagged safe (test setup only)."""
        return records.with_context(payment_safe_write=True)

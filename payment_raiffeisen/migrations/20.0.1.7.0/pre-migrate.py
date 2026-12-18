"""Bind the Raiffeisen payment methods created by the Odoo 19 -> 20 upgrade to XML ids.

Odoo 20 makes payment methods provider-specific (payment.method.provider_id). The
upgrade copies every method linked to our provider into new records owned by it,
without XML ids (and drops payment_raiffeisen.payment_method_dinacard). Our data
file now declares card / visa / mastercard / dinacard with provider_id; without
this script the noupdate XML would create a second copy of each.
"""

import logging

_logger = logging.getLogger(__name__)

CODES = ("card", "visa", "mastercard", "dinacard")


def migrate(cr, version):
    cr.execute(
        """
        SELECT res_id FROM ir_model_data
         WHERE module = 'payment_raiffeisen' AND name = 'payment_provider_raiffeisen'
        """
    )
    row = cr.fetchone()
    if not row:
        return
    provider_id = row[0]
    for code in CODES:
        xml_name = f"payment_method_{code}"
        cr.execute(
            "SELECT id FROM payment_method WHERE provider_id = %s AND code = %s ORDER BY id LIMIT 1",
            [provider_id, code],
        )
        method = cr.fetchone()
        if not method:
            continue
        cr.execute(
            "SELECT id, res_id FROM ir_model_data WHERE module = 'payment_raiffeisen' AND name = %s",
            [xml_name],
        )
        existing = cr.fetchone()
        if existing and existing[1] == method[0]:
            continue
        if existing:
            # An id left from 19 that points to a deleted record or to a
            # method of no/another provider: loading the XML would then
            # update that record or fail on (provider_id, code).
            cr.execute(
                "UPDATE ir_model_data SET res_id = %s, model = 'payment.method', noupdate = true"
                " WHERE id = %s",
                [method[0], existing[0]],
            )
            _logger.info("payment_raiffeisen: rebound %s from %s to payment.method %s",
                         xml_name, existing[1], method[0])
            continue
        cr.execute(
            """
            INSERT INTO ir_model_data (module, name, model, res_id, noupdate)
            VALUES ('payment_raiffeisen', %s, 'payment.method', %s, true)
            """,
            [xml_name, method[0]],
        )
        _logger.info("payment_raiffeisen: bound payment.method %s (%s) to %s", method[0], code, xml_name)

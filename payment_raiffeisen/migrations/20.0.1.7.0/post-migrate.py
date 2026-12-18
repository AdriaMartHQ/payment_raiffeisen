"""Re-enable this module's views after the Odoo 20 upgrade.

The upgrade service deactivates inherited views it cannot validate
before the modules are updated; the provider form (credentials, webhook
security) was among them. The XML does not set `active`, so updating
the module leaves it off. Post-migrate runs after the module's data is
reloaded.

Each view is re-enabled through the ORM, which validates its arch against
the parent (``ir.ui.view.write`` checks the XML when ``active`` changes). A
view that still does not validate stays off and is logged as an error
instead of breaking the form or the whole upgrade. Only views owned by this
module are touched.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

MODULE = "payment_raiffeisen"


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    cr.execute(
        """
        SELECT v.id, d.name
          FROM ir_ui_view v
          JOIN ir_model_data d ON d.model = 'ir.ui.view' AND d.res_id = v.id
         WHERE d.module = %s AND v.active IS NOT TRUE
        """,
        [MODULE],
    )
    for view_id, name in cr.fetchall():
        try:
            with cr.savepoint():
                env["ir.ui.view"].browse(view_id).write({"active": True})
        except Exception:
            _logger.exception(
                "%s: view %s (%s) does not validate on Odoo 20 and stays disabled",
                MODULE, name, view_id,
            )
        else:
            _logger.info("%s: re-enabled view %s (%s)", MODULE, name, view_id)

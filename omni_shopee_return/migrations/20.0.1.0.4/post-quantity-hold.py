# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Preserve unresolved quantity reviews from before the automatic credit gate."""


def migrate(cr, version):
    """Only an open alert for the return's own serial number proves a pending review."""
    cr.execute("""
        UPDATE sale_order AS so SET omni_shopee_return_quantity_hold = TRUE
          FROM mail_activity AS activity
         WHERE activity.active AND activity.res_model = 'sale.order'
           AND activity.res_id = so.id
           AND activity.omni_alert_key = 'shopee_return_quantity_mismatch:' || so.omni_shopee_return_sn
           AND so.omni_shopee_return_quantity_hold IS NOT TRUE
    """)

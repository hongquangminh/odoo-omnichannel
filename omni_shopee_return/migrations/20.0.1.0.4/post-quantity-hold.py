# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Preserve unresolved quantity reviews from before the automatic credit gate."""


def migrate(cr, version):
    """An alert for the return's own serial number proves a review; dismissing it does not settle the quantities.

    An open alert always holds. A dismissed one holds unless a credit note of the return is already posted."""
    cr.execute("""
        UPDATE sale_order AS so SET omni_shopee_return_quantity_hold = TRUE
          FROM mail_activity AS activity
         WHERE activity.res_model = 'sale.order'
           AND activity.res_id = so.id
           AND activity.omni_alert_key = 'shopee_return_quantity_mismatch:' || so.omni_shopee_return_sn
           AND so.omni_shopee_return_quantity_hold IS NOT TRUE
           AND (activity.active OR NOT EXISTS (
                SELECT 1
                  FROM sale_order_line AS line
                  JOIN sale_order_line_invoice_rel AS rel ON rel.order_line_id = line.id
                  JOIN account_move_line AS move_line ON move_line.id = rel.invoice_line_id
                  JOIN account_move AS move ON move.id = move_line.move_id
                 WHERE line.order_id = so.id AND move.move_type = 'out_refund' AND move.state = 'posted'))
    """)

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Tag historical English/Vietnamese notices once, independently of active languages.

Only shipped titles are recognized. Custom or manually edited historical titles
need operator review; runtime deduplication never guesses from translated text.
"""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Preserve open notices during the upgrade to stable markers."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    cr.execute("""
        UPDATE mail_activity AS activity SET activity_type_id = %s
          FROM omni_shopee_escrow AS escrow
         WHERE activity.res_model = 'omni.shopee.escrow' AND activity.res_id = escrow.id
           AND activity.activity_type_id = %s AND activity.active IS TRUE
           AND activity.summary IN (
               'Shopee Escrow Posting Error: ' || escrow.order_sn,
               'Lỗi hạch toán escrow Shopee: ' || escrow.order_sn)
    """, (env.ref('omni_shopee_payment.activity_type_escrow_posting_error').id,
          env.ref('mail.mail_activity_data_todo').id))
    env['mail.activity'].invalidate_model(['activity_type_id'])

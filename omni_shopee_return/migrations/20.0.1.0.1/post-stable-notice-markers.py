# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Tag historical English/Vietnamese notices once, independently of active languages.

Only shipped titles are recognized. Custom or manually edited historical titles
need operator review; runtime deduplication never guesses from translated text.
"""
import re

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Preserve open notices during the upgrade to stable markers."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    cr.execute("""
        SELECT message.id, message.body, currency.id, currency.name
          FROM mail_message AS message
          JOIN sale_order AS sale ON message.model = 'sale.order' AND message.res_id = sale.id
          -- Shopee return orders have no store of their own (omni_store_id is NULL);
          -- they belong to the store of their origin order.
          LEFT JOIN sale_order AS origin ON sale.omni_return_origin_id = origin.id
          JOIN omni_store AS store ON COALESCE(sale.omni_store_id, origin.omni_store_id) = store.id
          JOIN res_currency AS currency ON sale.currency_id = currency.id
         WHERE store.channel = 'shopee' AND message.omni_shopee_refund_key IS NULL
           AND message.message_type = 'notification' AND message.subtype_id = %s
           AND (message.body LIKE '%%<b>REFUND AMOUNT MISMATCH WARNING:</b>%%'
                OR message.body LIKE '%%<b>CẢNH BÁO LỆCH TIỀN HOÀN:</b>%%')
    """, (env.ref('mail.mt_comment').id,))
    for message_id, body, currency_id, currency_name in cr.fetchall():
        amount = re.search(
            r'\(([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?) ' + re.escape(currency_name) + r'\)', body)
        if amount:
            key = f'{currency_id}:{float(amount[1])}'
            env['mail.message'].browse(message_id).omni_shopee_refund_key = key

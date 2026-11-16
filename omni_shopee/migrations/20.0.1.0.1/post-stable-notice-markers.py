# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Tag historical English/Vietnamese notices once, independently of active languages.

Only shipped titles are recognized. Custom or manually edited historical titles
need operator review; runtime deduplication never guesses from translated text.
"""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Preserve open notices during the upgrade to stable markers."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    todo = env.ref('mail.mail_activity_data_todo').id
    for xmlid, titles in (
        ('omni_shopee.activity_type_import_held', [
            'Shopee: order import checkpoint held (dense window)',
            'Shopee: nhập đơn bị giữ mốc (cửa sổ dày)',
        ]),
        ('omni_shopee.activity_type_import_technical', [
            'Shopee: dense window needs technical attention',
            'Shopee: cửa sổ dày cần kỹ thuật xử lý',
        ]),
    ):
        cr.execute("""
            UPDATE mail_activity AS activity SET activity_type_id = %s
              FROM omni_store AS store
             WHERE activity.res_model = 'omni.store' AND activity.res_id = store.id
               AND store.channel = 'shopee' AND activity.activity_type_id = %s AND activity.active IS TRUE
               AND activity.summary = ANY(%s)
        """, (env.ref(xmlid).id, todo, titles))
    env['mail.activity'].invalidate_model(['activity_type_id'])

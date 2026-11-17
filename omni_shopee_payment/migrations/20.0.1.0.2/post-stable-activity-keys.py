# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Tag shipped English/Vietnamese legacy titles, including inactive languages.

Duplicate open reminders are archived, retaining their notes and assignees.
Custom historical titles need operator review; runtime never matches translations.
"""
from odoo import SUPERUSER_ID, api


def _mark(activity, key):
    """Keep one active reminder and retain duplicate records for audit."""
    existing = activity.search([
        ('res_model', '=', activity.res_model), ('res_id', '=', activity.res_id),
        ('omni_alert_key', '=', key), ('id', '!=', activity.id),
    ], limit=1)
    if existing:
        activity.active = False
    activity.omni_alert_key = key


def migrate(cr, version):
    """Idempotently mark open reminders within their owning Shopee records."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    todo = env.ref('mail.mail_activity_data_todo').id
    for model, key, prefixes in (
        ('omni.shopee.escrow', 'shopee_post_release_return',
         ('Return after escrow ', 'Hoàn trả sau khi escrow ')),
        ('sale.order', 'shopee_credit_note_creation_error',
         ('Shopee Return Credit Note Creation Error: ', 'Lỗi tạo credit note đơn hoàn Shopee: ')),
    ):
        activities = env['mail.activity'].search([
            ('res_model', '=', model), ('activity_type_id', '=', todo), ('omni_alert_key', '=', False),
            '|', ('summary', '=like', prefixes[0] + '%'), ('summary', '=like', prefixes[1] + '%'),
        ], order='id')
        for activity in activities:
            record = env[model].browse(activity.res_id).exists()
            if not record:
                continue
            if model == 'omni.shopee.escrow':
                titles = (prefixes[0] + record.order_sn + ' was settled',
                          prefixes[1] + record.order_sn + ' đã đối soát')
                store = record.store_id
            else:
                if not record.omni_is_return or not record.omni_shopee_return_sn:
                    continue
                titles = tuple(prefix + record.omni_shopee_return_sn for prefix in prefixes)
                store = record.omni_return_origin_id.omni_store_id
            if store.channel == 'shopee' and activity.summary in titles:
                _mark(activity, key)

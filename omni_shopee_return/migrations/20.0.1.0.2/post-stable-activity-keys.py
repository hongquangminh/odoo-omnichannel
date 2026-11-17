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
    prefixes = ('Shopee Cancellation/Return Mismatch: ', 'Shopee Hủy/Trả Chưa Khớp: ')
    activities = env['mail.activity'].search([
        ('res_model', '=', 'sale.order'), ('activity_type_id', '=', todo), ('omni_alert_key', '=', False),
        '|', ('summary', '=like', prefixes[0] + '%'), ('summary', '=like', prefixes[1] + '%'),
    ], order='id')
    for activity in activities:
        order = env['sale.order'].browse(activity.res_id).exists()
        if not order or order.omni_store_id.channel != 'shopee':
            continue
        prefix = next(prefix for prefix in prefixes if activity.summary.startswith(prefix))
        return_sn = activity.summary[len(prefix):]
        if return_sn:
            _mark(activity, 'shopee_return_mismatch:' + return_sn)

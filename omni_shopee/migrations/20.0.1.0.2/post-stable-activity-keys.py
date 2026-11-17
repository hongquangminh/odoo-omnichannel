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
    for key, prefixes in (
        ('shopee_status_update_error', ('Shopee Status Update Error: ', 'Shopee Cập Nhật Trạng Thái Lỗi: ')),
        ('shopee_order_cancellation', ('Shopee Order Cancellation: ', 'Shopee Hủy Đơn: ')),
        ('shopee_cancellation_request', ('Shopee Cancellation Request: ', 'Shopee Yêu Cầu Hủy: ')),
    ):
        activities = env['mail.activity'].search([
            ('res_model', '=', 'sale.order'), ('activity_type_id', '=', todo), ('omni_alert_key', '=', False),
            '|', ('summary', '=like', prefixes[0] + '%'), ('summary', '=like', prefixes[1] + '%'),
        ], order='id')
        for activity in activities:
            order = env['sale.order'].browse(activity.res_id).exists()
            if not order or order.omni_store_id.channel != 'shopee':
                continue
            refs = {order.name, order.omni_external_ref, order.client_order_ref}
            refs.update(env['omni.input.record'].search([('order_id', '=', order.id)]).mapped('name'))
            if any(activity.summary == prefix + ref for prefix in prefixes for ref in refs if ref):
                _mark(activity, key)

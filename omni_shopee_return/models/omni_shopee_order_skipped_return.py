# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring,missing-class-docstring
# pylint: disable=import-error,no-name-in-module,broad-exception-caught
"""Remember and replay returns pending their original order; ported from XEDAP R/ at 7c945c2."""
import logging

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import AccessError

_logger = logging.getLogger(__name__)

UNIQUE_CONSTRAINT = 'omni_shopee_order_skipped_return_store_return_uniq'
REPLAY_RESULTS = [
    ('pending', 'Chưa xử lý xong'),
    ('done', 'Đã xử lý'),
    ('closed', 'Kết thúc, không cần đơn hoàn'),
]


class ShopeeOrderSkippedReturn(models.Model):
    _name = 'omni.shopee.order.skipped.return'
    _description = 'Yêu cầu hoàn Shopee chờ đơn gốc'
    _order = 'first_seen desc, id desc'
    _rec_name = 'return_sn'
    _check_company_auto = True

    _store_return_uniq = models.Constraint(
        'unique(store_id, return_sn)',
        'Mỗi yêu cầu hoàn Shopee chỉ được ghi một lần.',
    )

    store_id = fields.Many2one(
        comodel_name='omni.store', string='Cửa hàng', required=True, index=True, ondelete='cascade',
        readonly=True, check_company=True)
    company_id = fields.Many2one(
        'res.company', related='store_id.company_id', store=True, index=True, readonly=True)
    order_sn = fields.Char(string='Mã đơn gốc', required=True, index=True, readonly=True)
    return_sn = fields.Char(string='Mã yêu cầu hoàn', required=True, readonly=True)
    first_seen = fields.Datetime(string='Thấy lần đầu', required=True, default=fields.Datetime.now, readonly=True)
    processed_at = fields.Datetime(string='Hoàn tất lúc', readonly=True)
    replay_result = fields.Selection(
        REPLAY_RESULTS, string='Kết quả', required=True, default='pending', readonly=True)
    replay_reason = fields.Text(string='Lý do', readonly=True)
    return_order_id = fields.Many2one('sale.order', string='Đơn hoàn', readonly=True, check_company=True)

    @api.model
    def _shopee_remember(self, store, order_sn, return_sn):
        return_sn = str(return_sn)
        if self.search_count([('store_id', '=', store.id), ('return_sn', '=', return_sn)]):
            return
        try:
            with self.env.cr.savepoint():
                self.create({'store_id': store.id, 'order_sn': order_sn, 'return_sn': return_sn})
        except psycopg2.errors.UniqueViolation as ex:
            if ex.diag.constraint_name != UNIQUE_CONSTRAINT:
                raise
            # remembered by another job at the same moment: one row is all that is needed

    @api.model
    def _shopee_enqueue_replay(self, store, order_sn):
        pending = self.search([
            ('store_id', '=', store.id), ('order_sn', '=', order_sn), ('processed_at', '=', False)])
        for rec in pending:
            # Own key: sharing the cron's key lets a queued cron job swallow the replay, and only the replay writes
            # the outcome on the row. Running both is safe, _shopee_process_return updates the existing return order.
            store.with_company(store.company_id).with_delay(
                identity_key=f'shopee_return_replay:{store.id}:{rec.return_sn}',
                description=f'{store.name}: Shopee Process Return {rec.return_sn} (origin {order_sn} imported)',
                channel='root.shopee',
            )._shopee_replay_pending_return(rec.id)

    def action_replay(self):
        """KT: run the replay again after fixing its cause (product mapping, manual confirmation...)."""
        if not self.env.user.has_group('account.group_account_user'):
            raise AccessError(self.env._('Chỉ kế toán Shopee được thực hiện thao tác này.'))
        self.sudo(False).check_access('read')
        for rec in self.filtered(lambda r: not r.processed_at):
            try:
                with self.env.cr.savepoint():
                    # The group and company read check above authorize only this pending-return replay.
                    rec.store_id.sudo().with_company(rec.company_id)._shopee_replay_pending_return(rec.id)
            except Exception as ex:  # noqa: BLE001 - shown on the row, the button can be pressed again
                rec.store_id._omni_reraise_if_transient(ex)
                _logger.warning('Shopee return replay failed (%s).', type(ex).__name__)
                # Record only a safe error category on the accounting-only pending row.
                rec.sudo().write({'replay_result': 'pending',
                                  'replay_reason': f'{fields.Datetime.now()} UTC: {type(ex).__name__}'})
        return True


class ShopeeOrderSkipped(models.Model):
    _inherit = 'omni.shopee.order.skipped'

    return_ids = fields.Many2many(
        comodel_name='omni.shopee.order.skipped.return', string='Yêu cầu hoàn', compute='_compute_return_ids')

    def _compute_return_ids(self):
        # Display pending returns for these skipped origins without changing their accounting-only ACL.
        returns = self.env['omni.shopee.order.skipped.return'].sudo().search([
            ('store_id', 'in', self.store_id.ids), ('order_sn', 'in', self.mapped('order_sn'))])
        for rec in self:
            rec.return_ids = returns.filtered(
                lambda r, rec=rec: r.store_id == rec.store_id and r.order_sn == rec.order_sn)

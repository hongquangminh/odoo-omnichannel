# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Escrow foundation ported from XEDAP P/ at 7c945c2."""
from datetime import timedelta, timezone

import psycopg2
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.omni_shopee.exceptions import raise_transient_error

from ..const import AMOUNT_FIELDS, ESCROW_STATES, FROZEN_FIELDS, SETTLEMENT_TYPES, SKIP_REASONS, UNFREEZE_KEY
from ..escrow_normalizer import normalize_escrow


class ShopeeEscrow(models.Model):
    """Normalized escrow with frozen settlement data and an auditable history."""

    _name = 'omni.shopee.escrow'
    _description = 'Shopee Escrow'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'release_time desc, id desc'
    _rec_name = 'order_sn'
    store_id = fields.Many2one('omni.store', required=True, index=True, ondelete='restrict')
    order_sn = fields.Char(required=True, index=True)
    order_id = fields.Many2one('sale.order', index=True, ondelete='set null')
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    currency_id = fields.Many2one('res.currency', help='Shopee currency of the order (from get_order_detail).')
    state = fields.Selection(ESCROW_STATES, required=True, default='pending', tracking=True, index=True)
    skip_reason = fields.Selection(SKIP_REASONS, tracking=True)
    review_reason = fields.Text()
    release_time = fields.Datetime()
    ready_since = fields.Datetime()
    escrow_amount = fields.Monetary()
    escrow_amount_after_adjustment = fields.Monetary()
    cost_of_goods_sold = fields.Monetary()
    original_cost_of_goods_sold = fields.Monetary()
    voucher_from_seller = fields.Monetary()
    voucher_from_shopee = fields.Monetary()
    coins = fields.Monetary()
    buyer_paid_shipping_fee = fields.Monetary()
    seller_return_refund = fields.Monetary()
    post_release_adjustment = fields.Monetary(
        help='Return claw-backs Shopee made after the release (refund after completion): part of a later '
             'wallet movement, not of this settlement.')

    return_order_sn_list = fields.Char()
    raw_data = fields.Json()
    refund_evidence = fields.Json(readonly=True, copy=False,
                                  help="Latest refund evidence fetched after settlement; never changes the booking.")

    line_ids = fields.One2many('omni.shopee.escrow.line', 'escrow_id')
    fee_total = fields.Monetary(compute='_compute_fee_total', store=True)
    receivable_at_check = fields.Monetary()
    difference = fields.Monetary()
    settlement_type = fields.Selection(SETTLEMENT_TYPES)
    settlement_id = fields.Many2one('omni.shopee.escrow.settlement')
    payment_id = fields.Many2one('account.payment')
    reconciled_line_ids = fields.Many2many('account.move.line', 'omni_shopee_escrow_reconciled_aml_rel',
                                           'escrow_id', 'line_id')

    settlement_log_ids = fields.One2many('omni.shopee.escrow.settlement', 'escrow_id')
    post_release_return = fields.Boolean(tracking=True)
    _integration_order_sn_unique = models.Constraint(
        'unique(store_id, order_sn)',
        'Mỗi đơn Shopee chỉ có một bản ghi escrow.',
    )

    @api.depends('line_ids.amount')
    def _compute_fee_total(self):
        for escrow in self:
            escrow.fee_total = sum(escrow.line_ids.mapped('amount'))

    def _apply_escrow_detail(self, detail, release_time=None):
        """Store the raw detail, the normalized amounts and the fee lines (never on frozen records)."""
        self.ensure_one()
        released = release_time or self.release_time
        release_ts = int(released.replace(tzinfo=timezone.utc).timestamp()) if released else None
        amounts, fee_lines = normalize_escrow(detail, release_ts=release_ts)
        integration = self.store_id
        vals = {field: amounts[field] for field in AMOUNT_FIELDS}
        vals['return_order_sn_list'] = amounts['return_order_sn_list']
        vals['post_release_adjustment'] = amounts['post_release_adjustment']
        vals['raw_data'] = detail
        if release_time:
            vals['release_time'] = release_time
        vals['line_ids'] = [(5, 0, 0)] + [
            (0, 0, dict(line, account_id=integration._shopee_fee_account(line['fee_type']).id))
            for line in fee_lines
        ]
        self.write(vals)

    def _is_frozen(self):
        self.ensure_one()
        return self.state == 'posted'

    def _unfreeze_allowed(self):
        # env.su cannot be obtained over RPC; the context key alone (client-controlled) is not enough.
        return bool(self.env.su and self.env.context.get(UNFREEZE_KEY))

    def _sudo_unfrozen(self):
        # Only the internal settlement path may unlock a posted escrow.
        return self.sudo().with_context(**{UNFREEZE_KEY: True})

    @api.model_create_multi
    def create(self, vals_list):
        if any('refund_evidence' in vals for vals in vals_list) and not self.env.su:
            raise AccessError(self.env._('Refund evidence can only be updated by the Shopee sync.'))
        return super().create(vals_list)

    def write(self, vals):
        if 'refund_evidence' in vals and not (
                self.env.su and self.env.context.get('shopee_refund_evidence_update')):
            raise AccessError(self.env._('Refund evidence can only be updated by the Shopee sync.'))
        touched = FROZEN_FIELDS.intersection(vals)
        if touched and not self._unfreeze_allowed():
            frozen = self.filtered(lambda escrow: escrow._is_frozen())
            if frozen:
                raise UserError(self.env._(
                    'Escrow %(sn)s đã đối soát: không sửa được %(fields)s.',
                    sn=', '.join(frozen.mapped('order_sn')), fields=', '.join(sorted(touched))))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_settled(self):
        if self.filtered('settlement_log_ids') or self.filtered(lambda escrow: escrow._is_frozen()):
            raise UserError(self.env._('Không xoá được escrow đã có lịch sử đối soát.'))

    def _sync_state_after_apply(self):
        """The only state transitions done by sync (spec §4.4 step 4, S1)."""
        self.ensure_one()
        released = bool(self.release_time)
        reopen_no_order = self.state == 'skipped' and self.skip_reason == 'no_order' and self.order_id
        if self.state == 'pending' or reopen_no_order:
            vals = {'state': 'ready' if released else 'pending', 'skip_reason': False}
            if released and not self.ready_since:
                vals['ready_since'] = fields.Datetime.now()
            self.write(vals)

    def _lock_row(self, nowait=True):
        """Row lock for one escrow; busy → transient (job retry / UI message)."""
        self.ensure_one()
        clause = 'FOR UPDATE NOWAIT' if nowait else 'FOR UPDATE'
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(f'SELECT id FROM omni_shopee_escrow WHERE id = %s {clause}', [self.id])
        except psycopg2.errors.LockNotAvailable:
            raise_transient_error(
                self.env, self.env._('Escrow %s đang được xử lý, thử lại sau.', self.order_sn), seconds=30)
        self.invalidate_recordset()
        return True

    def _to_review(self, reason):
        self.write({'state': 'to_review', 'review_reason': reason})
        self.message_post(body=reason)

    def _wait_or_timeout(self, reason):
        """Stay ready; after the configured wait, move to review (spec §4.5)."""
        days = self.store_id._shopee_payment_settings()['escrow_wait_days']
        if self.ready_since and fields.Datetime.now() - self.ready_since > timedelta(days=days):
            self._to_review(self.env._('Quá %(days)s ngày: %(reason)s', days=days, reason=reason))

    def _settlement_amount(self):
        """What Shopee paid at the release: the escrow after adjustments, without the return claw-backs
        made after it (spec §5.3 and Phase 9 acceptance findings, case 3)."""
        self.ensure_one()
        return self.escrow_amount_after_adjustment - self.post_release_adjustment

    def _return_sns(self):
        self.ensure_one()
        return [sn.strip() for sn in (self.return_order_sn_list or '').split(',') if sn.strip()]

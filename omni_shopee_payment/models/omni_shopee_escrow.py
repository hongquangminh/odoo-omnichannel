# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
# pylint: disable=too-many-return-statements,too-many-branches,too-many-locals
"""Escrow foundation ported from XEDAP P/ at 7c945c2."""
from datetime import timedelta, timezone

import logging

import psycopg2
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.omni_shopee.exceptions import ShopeeResponseFormatError, raise_transient_error

from ..const import (
    AMOUNT_FIELDS, COD_DERIVED_FIELDS, ESCROW_DATA_FIELDS, ESCROW_DATA_KEY, ESCROW_STATES, FROZEN_FIELDS,
    REFUND_EVIDENCE_KEY, SETTLEMENT_TYPES, SKIP_REASONS, UNFREEZE_KEY, _ESCROW_DATA_GRANT, _REFUND_EVIDENCE_GRANT,
    _UNFREEZE_GRANT,
)
from ..escrow_normalizer import adjustment_gap, normalize_escrow, post_release_adjustment


_logger = logging.getLogger(__name__)
_POST_GRANT = object()


class ShopeeEscrow(models.Model):
    """Normalized escrow with frozen settlement data and an auditable history."""

    _name = 'omni.shopee.escrow'
    _description = 'Shopee Escrow'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'release_time desc, id desc'
    _rec_name = 'order_sn'
    store_id = fields.Many2one('omni.store', required=True, index=True, ondelete='restrict')
    order_sn = fields.Char(required=True, index=True)
    order_id = fields.Many2one('sale.order', index=True, ondelete='set null', check_company=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    currency_id = fields.Many2one('res.currency', help='Shopee currency of the order (from get_order_detail).')
    state = fields.Selection(ESCROW_STATES, required=True, default='pending', tracking=True, index=True)
    skip_reason = fields.Selection(SKIP_REASONS, tracking=True)
    review_reason = fields.Text()
    release_time = fields.Datetime()
    ready_since = fields.Datetime()
    no_order_checked_at = fields.Datetime(copy=False)
    last_escrow_sync_at = fields.Datetime(readonly=True, copy=False)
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
    omni_payment_type = fields.Selection(
        related='order_id.omni_payment_type', store=True, index=True, string='Payment Type')
    omni_payment_method = fields.Char(related='order_id.omni_payment_method', string='Channel Payment Method')
    omni_cod_status = fields.Selection(related='order_id.omni_cod_status', store=True, string='COD Status')
    raw_data = fields.Json(groups='account.group_account_user')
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
        'Each Shopee order can have only one escrow record.',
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
        # sudo: cancellation preflight only reads the linked order; Billing may lack sale.order ACL.
        cancelled_empty = detail.get('order_income') == {} and self.sudo().order_id.state == 'cancel'
        amounts, fee_lines = normalize_escrow(detail, release_ts=release_ts, allow_empty=cancelled_empty)
        integration = self.store_id
        vals = {field: amounts[field] for field in AMOUNT_FIELDS}
        vals['return_order_sn_list'] = amounts['return_order_sn_list']
        vals['post_release_adjustment'] = amounts['post_release_adjustment']
        vals['raw_data'] = detail
        # Only a successful Shopee detail sync stamps this (#229): not creation, other writes or no_order rechecks.
        vals['last_escrow_sync_at'] = fields.Datetime.now()
        if release_time:
            vals['release_time'] = release_time
        vals['line_ids'] = [(5, 0, 0)] + [
            (0, 0, dict(line, account_id=integration._shopee_fee_account(line['fee_type']).id))
            for line in fee_lines
        ]
        self._write_synced(vals)

    def _is_frozen(self):
        self.ensure_one()
        return self.state == 'posted'

    def _unfreeze_allowed(self):
        # Needs both server-side elevation and the module sentinel: env.su cannot be obtained over RPC, and the
        # key alone is client-controlled, so any forgeable JSON value (True, '1', ...) is not a grant.
        return bool(self.env.su and self.env.context.get(UNFREEZE_KEY) is _UNFREEZE_GRANT)

    def _sudo_unfrozen(self):
        # sudo: technical write to unlock a posted escrow only from internal settlement/cancel paths.
        return self.sudo().with_context(**{UNFREEZE_KEY: _UNFREEZE_GRANT})

    def _refund_evidence_allowed(self):
        # Same two-part grant as _unfreeze_allowed: server-side elevation plus the module sentinel.
        return bool(self.env.su and self.env.context.get(REFUND_EVIDENCE_KEY) is _REFUND_EVIDENCE_GRANT)

    def _synced_write_allowed(self):
        # The sentinel is enough: a client cannot send it, and the caller's rights and record rules still apply.
        return self.env.su or self.env.context.get(ESCROW_DATA_KEY) is _ESCROW_DATA_GRANT

    def _with_synced_write(self):
        return self.with_context(**{ESCROW_DATA_KEY: _ESCROW_DATA_GRANT})

    def _write_synced(self, vals):
        """Write figures, links or states from the sync, the settlement or an action, with the caller's rights."""
        return self._with_synced_write().write(vals)

    @api.model
    def default_get(self, fields):  # pylint: disable=redefined-outer-name
        """Escrow data never comes from the client context or from a default value saved by a user."""
        guarded = ESCROW_DATA_FIELDS | {'refund_evidence'}
        defaults = super().default_get([name for name in fields if name not in guarded])
        if 'state' in fields:
            defaults['state'] = 'pending'
        return defaults

    @api.model
    def _check_cod_fields_not_written(self, vals_list):
        """The payment type and COD status of an escrow are those of its order, kept by the order's events:
        no caller writes them here (a stored related field would otherwise take the value and drift)."""
        if any(name in vals for vals in vals_list for name in COD_DERIVED_FIELDS) or any(
                f'default_{name}' in self.env.context for name in COD_DERIVED_FIELDS):
            raise UserError(self.env._('The payment type and COD status of an escrow follow its order.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._check_cod_fields_not_written(vals_list)
        if not self._synced_write_allowed():
            raise AccessError(self.env._('Escrows are created by the Shopee sync only.'))
        if any(vals.get('state') == 'posted' for vals in vals_list):
            raise AccessError(self.env._('Only settlement can mark an escrow as settled.'))
        if any('refund_evidence' in vals for vals in vals_list) and not self.env.su:
            raise AccessError(self.env._('Refund evidence can only be updated by the Shopee sync.'))
        escrows = super().create(vals_list)
        # sudo: accountants/sync may lack sale.order write ACL when refreshing COD status from new escrow.
        escrows.sudo().order_id._omni_refresh_cod_status()
        return escrows

    def write(self, vals):
        self._check_cod_fields_not_written([vals])
        if vals.get('state') == 'posted' and self.env.context.get('omni_escrow_post_grant') is not _POST_GRANT:
            raise AccessError(self.env._('Only settlement can mark an escrow as settled.'))
        if 'refund_evidence' in vals and not self._refund_evidence_allowed():
            raise AccessError(self.env._('Refund evidence can only be updated by the Shopee sync.'))
        touched = FROZEN_FIELDS.intersection(vals)
        if touched and not self._unfreeze_allowed():
            frozen = self.filtered(lambda escrow: escrow._is_frozen())
            if frozen:
                raise UserError(self.env._(
                    'Escrow %(sn)s is settled: cannot edit %(fields)s.',
                    sn=', '.join(frozen.mapped('order_sn')), fields=', '.join(sorted(touched))))
        locked = ESCROW_DATA_FIELDS.intersection(vals)
        if locked and not self._synced_write_allowed():
            raise AccessError(self.env._(
                'Escrow figures and states follow Shopee and the settlement: cannot edit %(fields)s. '
                'Use the buttons on the escrow instead.', fields=', '.join(sorted(locked))))
        # sudo: COD refresh reads linked orders; accountants settle escrows without sale.order write ACL.
        orders = self.sudo().order_id if {'state', 'order_id'}.intersection(vals) else self.env['sale.order']
        result = super().write(vals)
        if orders or 'order_id' in vals:
            # sudo: same COD refresh privilege as above after order_id may have changed.
            (orders | self.sudo().order_id)._omni_refresh_cod_status()
        return result

    def unlink(self):
        """Give readers the manual-handling action before the ORM checks the delete ACL."""
        if self and not self.env.context.get('module_uninstall') and (
                'omni_shopee_payment' not in self.env.registry.uninstalling_modules):
            self.check_access('read')
            self._unlink_except_settled()
        return super().unlink()

    @api.ondelete(at_uninstall=False)
    def _unlink_except_settled(self):
        # The ORM skips this hook during a real uninstall. Honor explicit uninstall cleanup too.
        if not self.env.context.get('module_uninstall'):
            raise UserError(self.env._('Shopee escrows cannot be deleted. Use "Mark as Handled Manually" instead.'))

    def _sync_state_after_apply(self):
        """The only state transitions done by sync (spec §4.4 step 4, S1)."""
        self.ensure_one()
        released = bool(self.release_time)
        if self.state == 'skipped' and self.skip_reason == 'no_order' and self.order_id:
            self._reopen_from_no_order()
        elif self.state == 'pending':
            vals = {'state': 'ready' if released else 'pending', 'skip_reason': False}
            if released and not self.ready_since:
                vals['ready_since'] = fields.Datetime.now()
            self._write_synced(vals)

    def _reopen_from_no_order(self):
        """Start a fresh invoice wait once, when a skipped escrow gains its order."""
        self.ensure_one()
        if self.state != 'skipped' or self.skip_reason != 'no_order' or not self.order_id:
            return
        self._write_synced({
            'state': 'ready' if self.release_time else 'pending',
            'skip_reason': False, 'review_reason': False,
            'ready_since': fields.Datetime.now() if self.release_time else False,
        })
        self.activity_ids.filtered(
            lambda activity: activity.omni_alert_key == 'shopee_escrow_reopen_blocked'
        ).action_feedback()

    def _shopee_reopen_blocker(self):
        """Optional accounting veto, called with the escrow row locked."""
        return False

    def _shopee_alert_reopen_blocker(self, reason):
        activity_xmlid = 'omni_shopee_payment.activity_type_escrow_posting_error'
        activity_type = self.env.ref(activity_xmlid)
        if self.activity_ids.filtered(lambda activity: activity.activity_type_id == activity_type):
            return
        self.activity_schedule(
            activity_xmlid, summary=self.env._('Shopee Escrow Reopening Blocked'),
            user_id=self._accounting_alert_user().id, note=reason,
            omni_alert_key='shopee_escrow_reopen_blocked',
        )

    def _lock_row(self):
        """Row lock for one escrow; busy → transient (job retry / UI message)."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    'SELECT id FROM omni_shopee_escrow WHERE id = %s FOR UPDATE NOWAIT', [self.id]
                )
        except psycopg2.errors.LockNotAvailable:
            raise_transient_error(
                self.env, self.env._('Escrow %s is being processed; try again later.', self.order_sn), seconds=30)
        self.invalidate_recordset()
        return True

    def _to_review(self, reason):
        self._write_synced({'state': 'to_review', 'review_reason': reason})
        self.message_post(body=reason)

    def _wait_or_timeout(self, reason):
        """Stay ready; after the configured wait, move to review (spec §4.5)."""
        days = self.store_id._shopee_payment_settings()['escrow_wait_days']
        if self.ready_since and fields.Datetime.now() - self.ready_since > timedelta(days=days):
            self._to_review(self.env._('After %(days)s days: %(reason)s', days=days, reason=reason))

    def _settlement_amount(self):
        """What Shopee paid at the release: the escrow after adjustments, without the return claw-backs
        made after it (spec §5.3 and Phase 9 acceptance findings, case 3)."""
        self.ensure_one()
        return self.escrow_amount_after_adjustment - self.post_release_adjustment

    def _return_sns(self):
        self.ensure_one()
        return [sn.strip() for sn in (self.return_order_sn_list or '').split(',') if sn.strip()]

    def _order_moves(self):
        self.ensure_one()
        # Re-evaluation reads this escrow's sale under accounting-only users.
        order = self.sudo().order_id
        moves = order.invoice_ids | order.omni_return_order_ids.invoice_ids
        return moves.with_env(self.env).filtered(
            lambda m: m.state == 'posted' and m.move_type in ('out_invoice', 'out_refund'))

    def _open_receivable_lines(self):
        return self._order_moves().line_ids.filtered(
            lambda line: line.account_id.account_type == 'asset_receivable' and not line.reconciled)

    def _return_orders(self):
        """The Odoo return orders of the returns Shopee lists on this escrow (cancelled requests are not listed)."""
        self.ensure_one()
        sns = self._return_sns()
        if not sns:
            return self.env['sale.order']
        # sudo: re-evaluation searches listed returns in this company; Billing may lack sale.order ACL.
        return self.env['sale.order'].sudo().search([
            ('omni_shopee_return_sn', 'in', sns), ('company_id', '=', self.company_id.id)])

    def _uncredited_return_orders(self):
        """Confirmed returns still needing a credit note, including ones absent at settlement."""
        self.ensure_one()
        # sudo: read linked origin returns under accounting-only users without sale.order ACL.
        return self.sudo().order_id.omni_return_order_ids.filtered(
            lambda order: order.state == 'sale' and order.omni_shopee_return_sn
            and not order.invoice_ids.filtered(lambda move: move.move_type == 'out_refund'
                                               and move.state != 'cancel'))

    def _refresh_refund_evidence(self, detail):
        self.ensure_one()
        self._lock_row()
        if self.state == 'posted' and detail.get('order_sn') == self.order_sn:
            # sudo: only sync writes fresh refund evidence; booking stays frozen for ordinary users.
            self.sudo().with_context(**{REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT}).write({'refund_evidence': detail})

    def _proves_listed_refunds(self, return_sns, refunded, kind):
        self.ensure_one()
        currency = self.currency_id or self.company_id.currency_id
        sns = list(dict.fromkeys(sn.strip() for sn in return_sns if sn and sn.strip()))
        if not sns or currency.compare_amounts(refunded, 0) >= 0:
            return False
        if len(sns) == 1:
            # shortcut: with one listed return any negative post-release adjustment counts as its refund, a penalty
            # included; Shopee gives no per-adjustment link to a return. Filter on adjustment_reason if accounting
            # finds such a case.
            return True
        if kind == 'claw_back':
            return False
        if kind == 'return_refund':
            # sudo: prove listed refunds in this company; Billing may lack sale.order ACL.
            orders = self.env['sale.order'].sudo().search([
                ('omni_shopee_return_sn', 'in', sns),
                ('company_id', '=', self.company_id.id),
            ])
            order_by_sn = {order.omni_shopee_return_sn: order for order in orders}
            if any(sn not in order_by_sn for sn in sns):
                return False
            if any(order_by_sn[sn].omni_shopee_refund_amount_missing
                   or currency.is_zero(order_by_sn[sn].omni_shopee_refund_amount) for sn in sns):
                return False
            amounts = [order_by_sn[sn].omni_shopee_refund_amount for sn in sns]
            return currency.compare_amounts(abs(refunded), sum(amounts)) >= 0
        return False

    def _has_fresh_refund_evidence(self, return_sn):
        self.ensure_one()
        detail = self.refund_evidence or {}
        return_sn = str(return_sn).strip() if return_sn else ''
        returns = [str(sn).strip() for sn in (detail.get('return_order_sn_list') or []) if str(sn).strip()]
        if self.state != 'posted' or not self.release_time or not return_sn or return_sn not in returns:
            return False
        release_ts = int(self.release_time.replace(tzinfo=timezone.utc).timestamp())
        amount = post_release_adjustment(detail.get('order_income') or {}, returns, release_ts)
        return self._proves_listed_refunds(returns, amount, 'claw_back')

    def _pending_return_reason(self):
        """Spec §5.2 (Phase 9 acceptance findings): only refunded returns block the escrow, and the escrow
        itself proves the refund (``seller_return_refund``), so each listed return only waits for its posted
        credit note. Shopee's return status is not used: it stays ACCEPTED long after the refund."""
        self.ensure_one()
        currency = self.currency_id or self.env.company.currency_id
        if not self.return_order_sn_list or not currency.compare_amounts(self.seller_return_refund, 0):
            return False
        orders = {order.omni_shopee_return_sn: order for order in self._return_orders()}
        for return_sn in self._return_sns():
            return_so = orders.get(return_sn)
            if not return_so:
                return 'missing:' + return_sn
            if not return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund' and m.state == 'posted'):
                if not return_so._shopee_refund_settled():
                    return 'unproven:' + return_sn
                return 'wait:' + return_sn
        return False

    def _projected_return_difference(self):
        """Return zero within tolerance, or None if the balance cannot be projected.

        The caller reads the linked released escrow with sudo because return triggers can run without
        accounting access. Posted credit notes already contribute to the open receivable.
        """
        self.ensure_one()
        orders = self._return_orders().filtered(lambda order: order.omni_return_origin_id == self.order_id)
        currency = self.currency_id
        if (not currency or set(orders.mapped('omni_shopee_return_sn')) != set(self._return_sns())
                or orders.currency_id - currency or self._order_moves().currency_id - currency):
            return None
        pending = orders.filtered(lambda order: not order.invoice_ids.filtered(
            lambda move: move.move_type == 'out_refund' and move.state == 'posted'))
        if not all(order._shopee_refund_settled() for order in pending):
            return None
        receivable = sum(self._open_receivable_lines().mapped('amount_residual_currency'))
        projected_receivable = receivable - sum(abs(order.amount_total) for order in pending)
        difference = projected_receivable - self._settlement_amount() - self.fee_total
        tolerance = self.store_id._shopee_payment_settings()['payment_tolerance']
        if currency.compare_amounts(abs(difference), tolerance) > 0:
            return difference
        # A single listed return proves the event, not that the deduction covers every credit.
        required = sum(abs(order.amount_total) for order in orders)
        if currency.compare_amounts(required, -self.seller_return_refund):
            if not self._return_voucher_explains_excess(required, difference):
                return None
        return 0.0

    def _return_voucher_explains_excess(self, required, difference):
        """A gross deduction may exceed net credits by the returned share of a seller voucher."""
        self.ensure_one()
        compare = self.currency_id.compare_amounts
        excess = -self.seller_return_refund - required
        income = (self.raw_data or {}).get('order_income') or {}
        if income.get('voucher_from_seller') is None or income.get('cost_of_goods_sold') is None:
            return False
        lines = self.order_id.order_line
        shipping = sum(lines.filtered('is_delivery').mapped('price_total'))
        discount = -sum(line.price_total for line in lines if line.omni_tax_alloc_type == 'voucher')
        if excess <= 0 or not discount > self.voucher_from_seller >= 0:
            return False
        return (not compare(shipping, self.buyer_paid_shipping_fee)
                and not compare(self.original_cost_of_goods_sold + shipping - discount, self.order_id.amount_total)
                and not compare(self.original_cost_of_goods_sold - self.cost_of_goods_sold, -self.seller_return_refund)
                and abs(difference) <= 1
                and not compare(excess, discount - self.voucher_from_seller + difference))

    def _try_post(self):
        for escrow in self:
            if escrow.state != 'ready' or escrow.settlement_type:
                continue
            escrow = escrow.with_company(escrow.company_id)
            escrow._lock_row()
            if escrow.state != 'ready' or escrow.settlement_type or not escrow.release_time:
                continue
            escrow._try_post_one()

    def _shopee_post_from_backlog(self):
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self._try_post()
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # Isolate permanent failures, preserve job retries.
            # Accounting failures need the shared retry classifier, without reading store credentials.
            self.env['omni.store']._omni_reraise_if_transient(ex)
            _logger.warning('Shopee escrow %s: backlog post failed [%s]', self.id, type(ex).__name__)
            summary = self.env._('Shopee Escrow Posting Error: %s', self.order_sn)
            note = self.env._(
                'Check the accounting settings and documents, then retry settlement. Error: %s',
                type(ex).__name__,
            )
            activity_type = self.env.ref('omni_shopee_payment.activity_type_escrow_posting_error')
            if not self.activity_ids.filtered(lambda activity: activity.activity_type_id == activity_type):
                self.activity_schedule(
                    'omni_shopee_payment.activity_type_escrow_posting_error',
                    summary=summary, user_id=self._accounting_alert_user().id, note=note)
            if not isinstance(ex, (UserError, ValidationError, AccessError)):
                self._to_review(note)

    def _accounting_alert_user(self):
        """Who handles a failed posting: never the cron's service user while a real owner exists.
        Store alert users (accounting) first, then the order's and the store's salesperson."""
        self.ensure_one()
        # sudo: accountants may lack omni.store read ACL; read only alert/salesperson recipients.
        store = self.store_id.sudo()
        # sudo: accountants may lack sale.order read ACL; read only the order salesperson.
        return (store.alert_user_ids.filtered('active')[:1]
                or self.sudo().order_id.user_id.filtered('active')
                or store.user_id.filtered('active') or self.env.user)

    def _adjustment_review_reason(self, tolerance):
        # The derived fee cancels the escrow change in the receivable check, even for conflicting amounts.
        # sudo: retry can run without raw payload access. Only return a reconciliation reason.
        income = (self.sudo().raw_data or {}).get('order_income') or {}
        if income.get('escrow_amount_after_adjustment') is None:
            return self.env._('Missing Shopee escrow amount after adjustment. Refresh the settlement before retrying.')
        try:
            gap = adjustment_gap(income, self.escrow_amount_after_adjustment - self.escrow_amount,
                                 currency=self.currency_id.name, has_returns=bool(self._return_sns()))
        except ShopeeResponseFormatError as exc:
            if exc.field == 'return_order_sn_list':
                return self.env._('Refund adjustment without a Shopee return reference. Check the settlement.')
            if exc.field == 'order_adjustment.currency':
                return self.env._('Adjustment currency missing or different from the escrow currency.')
            if exc.field == 'order_adjustment.date':
                return self.env._('Cannot determine whether the return adjustment was made before or after release.')
            return self.env._('Invalid Shopee adjustment amount. Check the settlement before retrying.')
        if self.currency_id.compare_amounts(gap, tolerance) > 0:
            return self.env._('Unexplained Shopee adjustment of %(gap)s. Check the settlement before retrying.',
                              gap=gap)
        return False

    def _try_post_one(self):
        self.ensure_one()
        currency = self.currency_id
        # Re-evaluation reads this escrow's sale under accounting-only users.
        order = self.sudo().order_id
        if not currency:
            self._to_review(self.env._("Cannot determine the order's Shopee currency: settlement blocked."))
            return
        if not order:
            self._write_synced({'state': 'skipped', 'skip_reason': 'no_order',
                                'review_reason': self.env._('Order %s is not yet in Odoo.', self.order_sn)})
            return
        moves = self._order_moves()
        invoices = moves.filtered(lambda m: m.move_type == 'out_invoice')
        if order.state == 'cancel':
            if invoices:
                self._to_review(self.env._('The order is cancelled but has a posted invoice: manual handling is '
                                           'required.'))
            elif currency.is_zero(self._settlement_amount()):
                self._write_synced({'state': 'skipped', 'skip_reason': 'cancelled_empty'})
            else:
                self._to_review(self.env._('The order is cancelled but escrow is not zero.'))
            return
        # sudo: Billing can settle invoices without read access to all linked sales orders.
        if moves.sudo().invoice_line_ids.sale_line_ids.order_id - (order | order.omni_return_order_ids):
            self._to_review(self.env._(
                'An invoice or credit note includes an unrelated sales order. Review the escrow manually.'))
            return
        if moves.currency_id - currency:
            self._to_review(self.env._('Invoice currency differs from escrow currency (%s).', currency.name))
            return
        if not invoices:
            self._wait_or_timeout(self.env._('no posted invoice yet'))
            return
        pending = self._pending_return_reason()
        if pending and pending.startswith('missing:'):
            self._to_review(self.env._('Return order %s was not found in Odoo.', pending[8:]))
            return
        if pending and pending.startswith('unproven:'):
            self._wait_or_timeout(self.env._(
                'waiting for Shopee to confirm the refund for return order %s', pending[9:]))
            return
        if pending:
            self._wait_or_timeout(self.env._('waiting for a credit note for return order %s', pending[5:]))
            return
        lines = self._open_receivable_lines()
        receivable = sum(lines.mapped('amount_residual_currency'))
        difference = receivable - self._settlement_amount() - self.fee_total
        self._write_synced({'receivable_at_check': receivable, 'difference': difference})
        tolerance = self.store_id._shopee_payment_settings()['payment_tolerance']
        if currency.compare_amounts(abs(difference), tolerance) > 0:
            reason = self.env._('Difference %(diff)s: receivable %(rec)s, escrow %(esc)s, fees %(fee)s.',
                                diff=difference, rec=receivable, esc=self._settlement_amount(),
                                fee=self.fee_total)
            self._to_review(reason)
            return
        if currency.is_zero(self._settlement_amount()) and self.line_ids:
            self._to_review(self.env._('Escrow is zero but has fees; handle manually.'))
            return
        reason = self._adjustment_review_reason(tolerance)
        if reason:
            self._to_review(reason)
            return
        self._post_settlement(lines)

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
# pylint: disable=too-many-return-statements,too-many-branches,too-many-locals
"""Escrow foundation ported from XEDAP P/ at 7c945c2."""
from datetime import timedelta, timezone

import logging

import psycopg2
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.omni_shopee.exceptions import raise_transient_error

from ..const import (
    AMOUNT_FIELDS, COD_DERIVED_FIELDS, ESCROW_STATES, FROZEN_FIELDS, REFUND_EVIDENCE_KEY, SETTLEMENT_TYPES,
    SKIP_REASONS, UNFREEZE_KEY, _REFUND_EVIDENCE_GRANT, _UNFREEZE_GRANT,
)
from ..escrow_normalizer import normalize_escrow, post_release_adjustment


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
        # Needs both server-side elevation and the module sentinel: env.su cannot be obtained over RPC, and the
        # key alone is client-controlled, so any forgeable JSON value (True, '1', ...) is not a grant.
        return bool(self.env.su and self.env.context.get(UNFREEZE_KEY) is _UNFREEZE_GRANT)

    def _sudo_unfrozen(self):
        # Only the internal settlement path may unlock a posted escrow.
        return self.sudo().with_context(**{UNFREEZE_KEY: _UNFREEZE_GRANT})

    def _refund_evidence_allowed(self):
        # Same two-part grant as _unfreeze_allowed: server-side elevation plus the module sentinel.
        return bool(self.env.su and self.env.context.get(REFUND_EVIDENCE_KEY) is _REFUND_EVIDENCE_GRANT)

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
        default_state = self.default_get(['state']).get('state') if any('state' not in v for v in vals_list) else False
        if any(vals.get('state', default_state) == 'posted' for vals in vals_list):
            raise AccessError(self.env._('Only settlement can mark an escrow as settled.'))
        if any('refund_evidence' in vals for vals in vals_list) and not self.env.su:
            raise AccessError(self.env._('Refund evidence can only be updated by the Shopee sync.'))
        escrows = super().create(vals_list)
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
        # sudo: COD refresh reads linked orders; accountants settle escrows without sale.order write ACL.
        orders = self.sudo().order_id if {'state', 'order_id'}.intersection(vals) else self.env['sale.order']
        result = super().write(vals)
        if orders or 'order_id' in vals:
            # sudo: same COD refresh privilege as above after order_id may have changed.
            (orders | self.sudo().order_id)._omni_refresh_cod_status()
        return result

    @api.ondelete(at_uninstall=False)
    def _unlink_except_settled(self):
        if self.filtered('settlement_log_ids') or self.filtered(lambda escrow: escrow._is_frozen()):
            raise UserError(self.env._('Cannot delete escrow with settlement history.'))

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
            self.write(vals)

    def _reopen_from_no_order(self):
        """Start a fresh invoice wait once, when a skipped escrow gains its order."""
        self.ensure_one()
        if self.state != 'skipped' or self.skip_reason != 'no_order' or not self.order_id:
            return
        self.write({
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

    def _lock_row(self, nowait=True):
        """Row lock for one escrow; busy → transient (job retry / UI message)."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                if nowait:
                    self.env.cr.execute(
                        'SELECT id FROM omni_shopee_escrow WHERE id = %s FOR UPDATE NOWAIT', [self.id]
                    )
                else:
                    self.env.cr.execute(
                        'SELECT id FROM omni_shopee_escrow WHERE id = %s FOR UPDATE', [self.id]
                    )
        except psycopg2.errors.LockNotAvailable:
            raise_transient_error(
                self.env, self.env._('Escrow %s is being processed; try again later.', self.order_sn), seconds=30)
        self.invalidate_recordset()
        return True

    def _to_review(self, reason):
        self.write({'state': 'to_review', 'review_reason': reason})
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
            amounts = [order_by_sn[sn].omni_shopee_refund_amount for sn in sns]
            if any(currency.is_zero(amt) for amt in amounts):
                return False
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
            if isinstance(ex, (UserError, ValidationError, AccessError)):
                summary = self.env._('Shopee Escrow Posting Error: %s', self.order_sn)
                activity_type = self.env.ref('omni_shopee_payment.activity_type_escrow_posting_error')
                if not self.activity_ids.filtered(lambda activity: activity.activity_type_id == activity_type):
                    self.activity_schedule(
                        'omni_shopee_payment.activity_type_escrow_posting_error',
                        summary=summary, user_id=self._accounting_alert_user().id,
                        note=self.env._('Check the accounting settings and documents, then retry settlement. '
                                        'Error: %s',
                                        type(ex).__name__))

    def _accounting_alert_user(self):
        """Who handles a failed posting: never the cron's service user while a real owner exists.
        Store alert users (accounting) first, then the order's and the store's salesperson."""
        self.ensure_one()
        store = self.store_id.sudo()
        return (store.alert_user_ids.filtered('active')[:1]
                or self.sudo().order_id.user_id.filtered('active')
                or store.user_id.filtered('active') or self.env.user)

    def _try_post_one(self):
        self.ensure_one()
        currency = self.currency_id
        # Re-evaluation reads this escrow's sale under accounting-only users.
        order = self.sudo().order_id
        if not currency:
            self._to_review(self.env._("Cannot determine the order's Shopee currency: settlement blocked."))
            return
        if not order:
            self.write({'state': 'skipped', 'skip_reason': 'no_order',
                        'review_reason': self.env._('Order %s is not yet in Odoo.', self.order_sn)})
            return
        moves = self._order_moves()
        invoices = moves.filtered(lambda m: m.move_type == 'out_invoice')
        if order.state == 'cancel':
            if invoices:
                self._to_review(self.env._('The order is cancelled but has a posted invoice: manual handling is '
                                           'required.'))
            elif currency.is_zero(self._settlement_amount()):
                self.write({'state': 'skipped', 'skip_reason': 'cancelled_empty'})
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
        self.write({'receivable_at_check': receivable, 'difference': difference})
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
        self._post_settlement(lines)

    def _release_date(self):
        return self.store_id._shopee_local_date(self.release_time)

    def _reconcile_capturing(self, lines):
        """Reconcile and return exactly the partials this call created (spec §4.5, T1)."""
        def partials():
            lines.invalidate_recordset(['matched_debit_ids', 'matched_credit_ids'])
            return lines.matched_debit_ids | lines.matched_credit_ids
        before = partials()
        to_reconcile = lines.filtered(lambda line: not line.reconciled)
        if to_reconcile:
            to_reconcile.reconcile()
        return partials() - before

    @staticmethod
    def _partial_snapshot(partials):
        return [{'id': p.id, 'debit_move_id': p.debit_move_id.id, 'credit_move_id': p.credit_move_id.id,
                 'amount': p.amount} for p in partials]

    def _payment_write_off_vals(self):
        self.ensure_one()
        settings = self.store_id._shopee_payment_settings()
        company = self.company_id
        date = self._release_date()
        entries = [(line.account_id, line.label, line.amount) for line in self.line_ids]
        if not self.currency_id.is_zero(self.difference):
            entries.append((settings['adjustment_account'], self.env._('Rounding Difference'),
                            self.difference))
        return [{
            'name': f'{self.order_sn} {label}',
            'account_id': account.id,
            'partner_id': settings['vendor_partner'].id,
            'currency_id': self.currency_id.id,
            'amount_currency': amount,
            'balance': self.currency_id._convert(amount, company.currency_id, company, date),
        } for account, label, amount in entries]

    def _wallet_method_line(self, inbound):
        journal = self.store_id._shopee_payment_settings()['wallet_journal']
        lines = journal.inbound_payment_method_line_ids if inbound else journal.outbound_payment_method_line_ids
        return lines[:1]

    def _settlement_preflight(self, inbound):
        """Re-check, right before posting, what the config constraint cannot guarantee (U5)."""
        missing = self.store_id._shopee_payment_config_missing()
        if missing:
            return self.env._('Missing settings: %s', ', '.join(missing))
        method_line = self._wallet_method_line(inbound)
        if not method_line:
            return self.env._('The Shopee wallet journal has no %s payment method.',
                              self.env._('inbound') if inbound else self.env._('outbound'))
        if not method_line.payment_account_id:
            return self.env._('Payment method "%s" on the Shopee wallet journal is missing an outstanding '
                              'account.', method_line.name)
        bad = self.line_ids.filtered(lambda line: not line.account_id)
        if bad:
            return self.env._('Fee lines without an account: %s', ', '.join(bad.mapped('label')))
        return False

    def _assert_payment_move(self, payment, write_offs, method_line):
        """Prove the journal entry really carries the liquidity line and every fee line (U5)."""
        move = payment.move_id
        if not move or move.state != 'posted':
            raise UserError(self.env._('Payment %s did not generate a posted entry.', payment.display_name))
        liquidity = move.line_ids.filtered(lambda line: line.account_id == method_line.payment_account_id)
        expected_liquidity = payment.amount if payment.payment_type == 'inbound' else -payment.amount
        if len(liquidity) != 1 or self.currency_id.compare_amounts(liquidity.amount_currency, expected_liquidity):
            raise UserError(self.env._('The payment entry has an incorrect wallet cash flow line.'))
        remaining = move.line_ids - liquidity
        pairs = []
        for vals in write_offs:
            match = remaining.filtered(
                lambda line, v=vals: line.account_id.id == v['account_id'] and line.partner_id.id == v['partner_id']
                and line.name == v['name']
                and not self.currency_id.compare_amounts(line.amount_currency, v['amount_currency']))[:1]
            if not match:
                raise UserError(self.env._('The payment entry is missing fee line "%s".', vals['name']))
            remaining -= match
            pairs.append((vals, match))
        return pairs

    def _link_fee_move_lines(self, pairs):
        """Remember which journal item booked each fee line (Phase 9 reads them back). ``pairs`` follow
        ``_payment_write_off_vals``: the fee lines first, in order, then the optional rounding line (no
        escrow line, so ``zip`` stops before it). Called while the escrow is still ``ready``."""
        for line, (_vals, move_line) in zip(self.line_ids, pairs):
            line.write({'move_line_id': move_line.id})

    def _assert_reconciled(self, lines, created, allow_difference=False):
        """Every settled line is closed, checked line by line (U5, plan rev. 3).

        A signed sum is not a proof: +100 and -100 left open sum to zero. ``line.reconciled`` is
        True only when both ``amount_residual`` (company currency) and ``amount_residual_currency``
        are zero (``account_move_line.py:877-880``), so it covers both currencies.
        ``allow_difference`` (reconcile-only branch): when ``self.difference`` is non-zero, exactly
        one line may stay open, by exactly ``self.difference`` (same sign: difference = open
        receivable - escrow - fees, and escrow = fees = 0 there).
        """
        lines.invalidate_recordset(['amount_residual', 'amount_residual_currency', 'reconciled'])
        if not created:
            raise UserError(self.env._('Could not create receivable reconciliation.'))
        open_lines = lines.filtered(lambda line: not line.reconciled)
        if allow_difference and not self.currency_id.is_zero(self.difference):
            if len(open_lines) == 1 and not self.currency_id.compare_amounts(
                    open_lines.amount_residual_currency, self.difference):
                return
        elif not open_lines:
            return
        raise UserError(self.env._('Receivable remains open after reconciliation: %s', ', '.join(
            f'{line.move_id.name} {line.amount_residual_currency}' for line in open_lines)))

    def _write_posted_settlement(self, vals):
        """Publish the completed settlement with the caller's existing permissions."""
        self.ensure_one()
        self.with_context(omni_escrow_post_grant=_POST_GRANT).write(dict(vals, state='posted'))

    def _post_settlement(self, receivable_lines):
        self.ensure_one()
        amount = self._settlement_amount()
        inbound = amount > 0
        problem = self._settlement_preflight(inbound)
        if problem:
            self._to_review(problem)
            return
        # Settlement history is append-only for ordinary accounting users.
        settlement_model = self.env['omni.shopee.escrow.settlement'].sudo()
        covered = [(6, 0, self._order_moves().ids)]  # every document the receivable check counted
        try:
            with self.env.cr.savepoint():
                if self.currency_id.is_zero(amount):
                    created = self._reconcile_capturing(receivable_lines)
                    self._assert_reconciled(receivable_lines, created, allow_difference=True)
                    settlement = settlement_model.create({
                        'escrow_id': self.id, 'settlement_type': 'reconcile', 'move_ids': covered,
                        'line_ids': [(6, 0, receivable_lines.ids)], 'partial_ids': [(6, 0, created.ids)],
                        'partial_snapshot': self._partial_snapshot(created)})
                    vals = {'settlement_type': 'reconcile', 'reconciled_line_ids': [(6, 0, receivable_lines.ids)]}
                    if not self.currency_id.is_zero(self.difference):
                        self.message_post(body=self.env._(
                            'A difference of %s remains within tolerance; left open on the receivable.',
                            self.difference))
                else:
                    method_line = self._wallet_method_line(inbound)
                    write_offs = self._payment_write_off_vals()
                    payment = self.env['account.payment'].create({
                        'payment_type': 'inbound' if inbound else 'outbound',
                        'partner_type': 'customer',
                        'partner_id': receivable_lines.partner_id.commercial_partner_id[:1].id,
                        'amount': abs(amount),
                        'currency_id': self.currency_id.id,
                        'journal_id': self.store_id._shopee_payment_settings()['wallet_journal'].id,
                        'payment_method_line_id': method_line.id,
                        'date': self._release_date(),
                        'memo': self.order_sn,
                        'write_off_line_vals': write_offs,
                    })
                    payment.action_post()
                    pairs = self._assert_payment_move(payment, write_offs, method_line)
                    payment_receivable = payment.move_id.line_ids.filtered(
                        lambda line: line.account_id.account_type == 'asset_receivable')
                    lines = receivable_lines | payment_receivable
                    created = self._reconcile_capturing(lines)
                    self._assert_reconciled(lines, created)
                    self._link_fee_move_lines(pairs)
                    settlement = settlement_model.create({
                        'escrow_id': self.id, 'settlement_type': 'payment', 'payment_id': payment.id,
                        'move_ids': covered, 'line_ids': [(6, 0, lines.ids)], 'partial_ids': [(6, 0, created.ids)],
                        'partial_snapshot': self._partial_snapshot(created)})
                    vals = {'settlement_type': 'payment', 'payment_id': payment.id}
                self._write_posted_settlement(dict(vals, settlement_id=settlement.id, review_reason=False))
        except (UserError, ValidationError) as ex:
            # Accounting failures need the shared retry classifier, without reading store credentials.
            self.env['omni.store']._omni_reraise_if_transient(ex)
            self._to_review(self.env._('Cannot settle: %s', ex.args[0]))
            return
        label = dict(self._fields['settlement_type'].selection)[self.settlement_type]
        self.message_post(body=self.env._('Escrow settled (%s).', label))
        if not self.currency_id.is_zero(self.post_release_adjustment):
            self.message_post(body=self.env._(
                'Shopee reclaimed %(amount)s after the release date (return after order completion): this amount '
                'is outside the settled release; the return credit note is handled as a return after settlement '
                '(Shopee wallet).',
                amount=self.post_release_adjustment))
        # sudo: chatter on the origin order; accountants settle without sale.order write ACL.
        self.sudo().order_id.message_post(body=self.env._('Shopee escrow %s is settled.', self.order_sn))

    def _reevaluate_for_origin(self, order):
        escrows = self.search([('order_id', 'in', order.ids)])
        escrows.filtered(lambda e: e.state == 'ready')._try_post()
        for escrow in escrows.filtered(lambda e: e.state == 'posted'):
            escrow._check_post_release_return()

    def _late_open_refunds(self):
        """Posted credit notes of the order outside the settlement coverage that are still open."""
        self.ensure_one()
        covered = self.settlement_id.move_ids | self.settlement_id.line_ids.move_id
        refunds = self._order_moves().filtered(lambda m: m.move_type == 'out_refund')
        return (refunds - covered).filtered(lambda m: not m.currency_id.is_zero(m.amount_residual))

    def _check_post_release_return(self):
        """Spec §5.3 + Phase 8 C10: flag a posted escrow while a credit note it did not cover is open.

        Coverage, not dates: a refund drafted before the settlement but posted after it is not in
        ``settlement_id.move_ids`` and is therefore detected. ``move_ids`` also holds credit notes
        already reconciled by hand at settlement time, which ``line_ids`` (open lines only) misses;
        ``line_ids`` stays in the union for settlements recorded before ``move_ids`` existed.
        Locked and two-way: the flag follows the open late credit notes (set while one is open,
        cleared with its activity once all are closed), so re-running it never re-flags a credit
        note that Phase 8 (or an accountant) already closed, and never adds a second activity.
        """
        posted = self.filtered(lambda e: e.state == 'posted').sorted('id')
        if not posted:
            return
        for escrow in posted:
            escrow._lock_row()
        locked = posted.filtered(lambda e: e.state == 'posted')
        if not locked:
            return
        activities_by_escrow = {}
        # System alert lookup runs under sudo because callers may not have read ACL on all assigned activities.
        for act in self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'omni.shopee.escrow'),
            ('res_id', 'in', locked.ids),
            ('omni_alert_key', '=', 'shopee_post_release_return'),
        ]):
            activities_by_escrow[act.res_id] = activities_by_escrow.get(act.res_id, self.env['mail.activity']) | act
        for escrow in locked:
            late = escrow._late_open_refunds()
            summary = self.env._('Return after escrow %s was settled', escrow.order_sn)
            activities = activities_by_escrow.get(escrow.id, self.env['mail.activity'])
            just_flagged = False
            if late and not escrow.post_release_return:
                escrow.write({'post_release_return': True})
                just_flagged = True
            elif not late and escrow.post_release_return:
                escrow.write({'post_release_return': False})
                # sudo: bypass mail.activity record rules to close system alerts regardless of assignee.
                activities.sudo().action_feedback(feedback=self.env._(
                    'The credit note for the return after settlement is closed.'))
                continue
            if just_flagged and not activities:
                # sudo: bypass mail.activity ACL to schedule system alert for the configured accounting user.
                escrow.sudo().activity_schedule(
                    'mail.mail_activity_data_todo',
                    summary=summary,
                    user_id=escrow._accounting_alert_user().id,
                    omni_alert_key='shopee_post_release_return',
                    note=self.env._("Credit note %s is still open; Shopee's deduction will be handled in wallet "
                                    'reconciliation.',
                                    ', '.join(late.mapped('name'))),
                )

    def _check_manager(self):
        """Restrict cancellation and reopening to accounting managers."""
        if not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(self.env._('Only accounting managers may perform this action.'))

    def action_cancel_settlement(self, reason):
        """Validate ownership of all partials before undoing only this settlement."""
        self.ensure_one()
        self._check_manager()
        self.check_access('write')
        if not (reason or '').strip():
            raise UserError(self.env._('Enter a cancellation reason.'))
        self._lock_row()
        settlement = self.settlement_id
        if self.state != 'posted' or not settlement or settlement.cancelled_at:
            raise UserError(self.env._('Escrow %s is not settled.', self.order_sn))
        own = settlement.partial_ids.exists()
        if len(own) != len(settlement.partial_snapshot or []):
            raise UserError(self.env._('Part of the escrow reconciliation was removed manually: manual handling '
                                       'is required.'))
        if settlement.settlement_type == 'payment':
            own_lines = settlement.payment_id.move_id.line_ids
            foreign = (own_lines.matched_debit_ids | own_lines.matched_credit_ids) - own
            if foreign:
                raise UserError(self.env._('The payment was reconciled with another document (%s): manual '
                                           'handling is required.',
                                           ', '.join(str(pid) for pid in foreign.ids)))
        self._cancel_settlement_unfrozen(reason)

    def _cancel_settlement_unfrozen(self, reason):
        """Private: only reachable through action_cancel_settlement (checks done there)."""
        escrow = self._sudo_unfrozen()
        settlement = escrow.settlement_id
        settlement.partial_ids.exists().unlink()
        escrow.line_ids.write({'move_line_id': False})  # the payment move is deleted below; do not rely on set null
        if settlement.settlement_type == 'payment':
            settlement.payment_id.action_draft()
            settlement.payment_id.action_cancel()
        settlement.write({'cancelled_at': fields.Datetime.now(), 'cancelled_by': self.env.user.id,
                          'cancel_reason': reason})
        escrow.write({
            'state': 'to_review', 'settlement_type': False, 'settlement_id': False, 'payment_id': False,
            'reconciled_line_ids': [(5, 0, 0)], 'difference': 0.0, 'receivable_at_check': 0.0,
            'review_reason': self.env._(
                'Settlement cancelled by %(user)s: %(reason)s', user=self.env.user.name, reason=reason),
        })
        escrow.message_post(body=escrow.review_reason)

    def action_retry(self):
        """Re-evaluate corrected review records using the caller accounting permissions."""
        self.check_access('write')
        for escrow in self.filtered(lambda e: e.state == 'to_review').sorted('id'):
            escrow._lock_row()
            if escrow.state != 'to_review':
                continue
            escrow.write({'state': 'ready' if escrow.release_time else 'pending', 'review_reason': False,
                          'ready_since': fields.Datetime.now() if escrow.release_time else False})
            escrow._try_post()

    def action_mark_manual(self, reason):
        """Keep manually handled escrows out of automatic settlement."""
        self.check_access('write')
        if not (reason or '').strip():
            raise UserError(self.env._('Enter a reason.'))
        for escrow in self.sorted('id'):
            escrow._lock_row()
            if escrow.state == 'posted':
                raise UserError(self.env._('Escrow is settled: cancel the settlement first.'))
            escrow.write({'state': 'skipped', 'skip_reason': 'manual', 'review_reason': reason})
            escrow.message_post(body=self.env._('Marked as handled manually: %s', reason))

    def action_reopen(self):
        """Let accounting managers reopen manually skipped records."""
        self._check_manager()
        self.check_access('write')
        for escrow in self.filtered(lambda e: e.state == 'skipped' and e.skip_reason == 'manual').sorted('id'):
            escrow._lock_row()
            if escrow.state != 'skipped' or escrow.skip_reason != 'manual':
                continue
            escrow.write({'state': 'ready' if escrow.release_time else 'pending', 'skip_reason': False,
                          'ready_since': fields.Datetime.now() if escrow.release_time else False})
            escrow.message_post(body=self.env._('Reopened by %s', self.env.user.name))

    def action_open_reason_wizard(self):
        """Collect the reason without elevating the caller permissions."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'omni.shopee.escrow.reason.wizard', 'view_mode': 'form',
            'target': 'new',
            'context': {'default_escrow_id': self.id, 'default_action': self.env.context.get('reason_action')},
        }

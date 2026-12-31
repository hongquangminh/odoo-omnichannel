# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Sale links and refund evidence ported from XEDAP P/ at 7c945c2."""
from datetime import timezone
import logging

import psycopg2

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import html2plaintext, plaintext2html

from ..escrow_normalizer import post_release_adjustment, return_adjustments_match
from ..const import (
    COD_STATUS_KEY, COD_STATUSES, RRAOC_ESCROW_WAIT_ALERT_KEY, SHOPEE_NO_GOODS_LOGISTICS, _COD_STATUS_GRANT,
)

_logger = logging.getLogger(__name__)
BUSINESS_ERRORS = (UserError, ValidationError, AccessError)


class SaleOrder(models.Model):
    """Expose escrow evidence without widening store access."""

    _inherit = 'sale.order'

    omni_shopee_escrow_ids = fields.One2many('omni.shopee.escrow', 'order_id', string='Shopee Escrow')
    omni_shopee_escrow_count = fields.Integer(compute='_compute_omni_shopee_escrow_count')
    # Stored and event-driven, not computed: the wallet module (which depends on this one) reports failed
    # deliveries through _omni_set_cod_status, so there is no @api.depends across the module boundary.
    omni_cod_status = fields.Selection(
        COD_STATUSES, string='COD Status', index=True, copy=False, readonly=True,
        help='Where the cash on delivery collected for this order stands. Only set on COD orders.')

    @api.depends('omni_shopee_escrow_ids')
    def _compute_omni_shopee_escrow_count(self):
        for order in self:
            order.omni_shopee_escrow_count = len(order.omni_shopee_escrow_ids)

    def _omni_cod_status_granted(self):
        """True on the internal path only: a superuser environment carrying the sentinel object, which neither
        a client-supplied context (JSON) nor a plain ``True`` can reproduce."""
        return bool(self.env.su and self.env.context.get(COD_STATUS_KEY) is _COD_STATUS_GRANT)

    def _omni_cod_status_guard(self, vals_list):
        if self._omni_cod_status_granted():
            return
        if any('omni_cod_status' in vals for vals in vals_list) or 'default_omni_cod_status' in self.env.context:
            raise UserError(self.env._(
                'The COD status follows the escrow and the wallet and cannot be set by hand.'))

    def _omni_cod_status_internal(self):
        """These orders, in the environment that may write the COD status (sudo and the sentinel)."""
        return self.sudo().with_context(**{COD_STATUS_KEY: _COD_STATUS_GRANT, 'tracking_disable': True})

    @api.model_create_multi
    def create(self, vals_list):
        self._omni_cod_status_guard(vals_list)
        orders = super().create(vals_list)
        orders._omni_refresh_cod_status()
        return orders

    def write(self, vals):
        self._omni_cod_status_guard([vals])
        result = super().write(vals)
        if 'state' in vals or 'omni_payment_type' in vals:
            self._omni_refresh_cod_status()
        return result

    def _omni_cod_status_target(self, released):
        """The status the order's own facts give; ``released``: an escrow of the order is settled."""
        self.ensure_one()
        if self.omni_payment_type != 'cod':
            return False
        if self.omni_cod_status == 'failed_loss':
            return 'failed_loss'  # only an FSF reported by the wallet sets it, and nothing here undoes it
        if self.state == 'cancel':
            return 'cancelled'
        if self.state != 'sale':
            return False
        return 'released' if released else 'waiting_release'

    def _omni_refresh_cod_status(self):
        """Event hook: recompute the COD status of these orders from the order and its settled escrows.

        Called when an order is created, confirmed, cancelled or classified, and when one of its escrows is
        settled, unsettled or linked. Written with sudo: accountants settle escrows without write access to
        sale orders, and only this one technical field is touched."""
        orders = self.sudo().filtered(lambda order: order.omni_payment_type == 'cod' or order.omni_cod_status)
        if not orders:
            return
        # sudo: escrow settlement lookup for COD; accountants lack sale.order write access (see docstring).
        settled = {order.id for [order] in self.env['omni.shopee.escrow'].sudo()._read_group(
            [('order_id', 'in', orders.ids), ('state', '=', 'posted')], ['order_id'])}
        by_status = {}
        for order in orders:
            target = order._omni_cod_status_target(order.id in settled)
            if order.omni_cod_status != target:
                by_status[target] = by_status.get(target, self.browse()) | order
        for status, group in by_status.items():
            group._omni_cod_status_internal().write({'omni_cod_status': status})

    def _omni_set_cod_status(self, value, reason=None):
        """Set the COD status of the COD orders among ``self`` and return them (empty: nothing to track).

        Public entry for modules built on top of this one (the Shopee wallet reports failed deliveries here).
        Orders that are not COD keep no status. ``reason`` is noted on the order when the status changes."""
        if value not in dict(COD_STATUSES):
            raise ValueError(f'Unknown COD status {value!r}')
        # sudo: billing/escrow triggers may lack sale.order read ACL; filter COD orders before technical write.
        orders = self.sudo().filtered(lambda order: order.omni_payment_type == 'cod')
        changed = orders.filtered(lambda order: order.omni_cod_status != value)
        changed._omni_cod_status_internal().write({'omni_cod_status': value})
        if reason:
            for order in changed:
                order.message_post(body=reason)
        return orders

    def _shopee_is_return(self):
        self.ensure_one()
        return self.omni_is_return and bool(self.omni_shopee_return_sn)

    def _shopee_refund_escrows(self):
        """Released escrows of the origin order that list this return (sudo: triggers run as any user)."""
        self.ensure_one()
        # sudo: billing triggers run as any user; read released escrow evidence only for the linked origin.
        escrows = self.sudo().omni_return_origin_id.omni_shopee_escrow_ids.filtered('release_time')
        return escrows.filtered(lambda escrow: self.omni_shopee_return_sn in escrow._return_sns())

    def _shopee_refund_settled(self):
        """Shopee really refunded this return (Phase 9 acceptance findings).

        Shopee's return status stays ACCEPTED long after the refund, so Shopee's REFUND_PAID report (remembered
        in ``omni_shopee_refund_paid``) is one signal among three: the released escrow deducted it
        (``seller_return_refund``, refund before completion), or the escrow was settled and Shopee took money
        back after the release (refund after completion; the credit note then comes after the settlement,
        spec §5.3). CLOSED alone proves nothing (D8, 22/10/2026)."""
        self.ensure_one()
        if self.omni_shopee_refund_paid:
            return True
        # sudo: billing triggers run as any user; inspect fresh escrow evidence on the linked origin only.
        if any(escrow._has_fresh_refund_evidence(self.omni_shopee_return_sn)
               for escrow in self.sudo().omni_return_origin_id.omni_shopee_escrow_ids):
            return True
        for escrow in self._shopee_refund_escrows():
            if escrow._proves_listed_refunds(escrow._return_sns(), escrow.seller_return_refund, 'return_refund'):
                return True
            if escrow.state == 'posted' and escrow._proves_listed_refunds(
                    escrow._return_sns(), escrow.post_release_adjustment, 'claw_back'):
                return True
        return False

    def _shopee_goods_expected(self):
        """Whether goods come back: by the return shipping, not the solution the buyer picked (a "return and
        refund" whose pickup was cancelled, or never started, brings nothing). Unknown shipping status
        (returns imported before the field existed): expected, as before."""
        self.ensure_one()
        return not (self.omni_shopee_return_solution == 'REFUND_ONLY'
                    or self.omni_shopee_reverse_logistics_status in SHOPEE_NO_GOODS_LOGISTICS)

    def _shopee_late_refund_matches(self, escrow):
        """A later recovery must cover this return, gross or net of the original release fees."""
        detail = escrow.refund_evidence or escrow.raw_data or {}
        sns = {sn.strip() for sn in detail.get('return_order_sn_list') or [] if sn.strip()}
        if sns != {self.omni_shopee_return_sn} or escrow.currency_id != self.currency_id:
            return False
        income = detail.get('order_income') or {}
        if not return_adjustments_match(income, self.currency_id):
            return False
        release_ts = int(escrow.release_time.replace(tzinfo=timezone.utc).timestamp())
        # Shopee supplies no per-line return ID. Never pool penalties or unknown reasons into a refund.
        refunds = [entry for entry in income.get('order_adjustment') or []
                   if str(entry.get('adjustment_reason')).strip().casefold() in {'refund', 'trả hàng/ hoàn tiền'}]
        recovered = -post_release_adjustment({'order_adjustment': refunds}, sns, release_ts)
        if recovered <= 0:
            return False
        total = abs(self.amount_total)
        compare = self.currency_id.compare_amounts
        if not compare(recovered, total):
            return True
        # A configurable settlement write-off isn't a refund. Allow at most one unit of fee rounding.
        if escrow.fee_total <= 0 or abs(escrow.difference) > self.currency_id.rounding:
            return False
        return (not compare(recovered, escrow._settlement_amount())
                and not compare(recovered + escrow.fee_total + escrow.difference, total)
                and not escrow.line_ids.filtered(lambda line: line.fee_type == 'adjustment'))

    def _shopee_refund_mismatch_blocker(self):
        """A buyer discount can explain a mismatch only once the seller settlement balances."""
        self.ensure_one()
        # sudo: detect invoice reversals even when the triggering user cannot read accounting documents.
        moves = self.sudo().omni_return_origin_id.invoice_ids
        invoices = moves.filtered(lambda move: move.move_type == 'out_invoice' and move.state == 'posted')
        if (moves | invoices.reversal_move_ids).filtered(
                lambda move: move.move_type == 'out_refund' and move.state != 'cancel'):
            return self.env._('The original sale already has a credit note. Ask an accountant to check for '
                              'a duplicate before issuing another credit note.')
        # The linked escrows are already elevated for triggers without accounting read access.
        escrows = self._shopee_refund_escrows().filtered(
            lambda escrow: escrow.state != 'posted' and escrow.seller_return_refund < 0)
        balanced = False
        for escrow in escrows:
            difference = escrow._projected_return_difference()
            if difference is None:
                continue
            if difference:
                return self.env._('The Shopee escrow would be out of balance by %(difference)s. '
                                  'Check the refund before creating a credit note.',
                                  difference=abs(difference))
            income = (escrow.raw_data or {}).get('order_income') or {}
            if return_adjustments_match(income, self.currency_id):
                balanced = True
        amount = self.omni_shopee_paid_amount
        if balanced or not self.currency_id.compare_amounts(amount, abs(self.amount_total)):
            return False
        # sudo: billing triggers only inspect posted evidence for this return's origin.
        posted = self.sudo().omni_return_origin_id.omni_shopee_escrow_ids.filtered(
            lambda escrow: escrow.state == 'posted' and escrow.release_time)
        if any(self._shopee_late_refund_matches(escrow) for escrow in posted):
            return False
        if not amount:
            return self.env._(
                'No positive refund amount confirmed by Shopee. Wait for escrow reconciliation '
                'or ask an accountant to review and issue the credit note manually.')
        return self.env._(
            'The Shopee refund (%(refund)s) differs from the return total (%(total)s). '
            'Wait for escrow reconciliation or ask an accountant to review and issue the credit note manually.',
            refund=amount, total=abs(self.amount_total))

    def _shopee_credit_note_blocker(self, manual=False):
        return self._shopee_credit_note_wait_blocker(manual) or (
            False if manual else self._shopee_refund_mismatch_blocker())

    def _shopee_rraoc_waits_for_escrow(self, origin):
        """Wait only while an unsettled release can still settle before this RRAOC credit note."""
        # sudo: billing triggers read only the origin's store sync scope and escrows to decide posting order.
        origin_sudo = origin.sudo()
        escrows = origin_sudo.omni_shopee_escrow_ids
        released = escrows.filtered('release_time')
        if released:
            return any(
                escrow.state in ('ready', 'to_review')
                and not (self.omni_shopee_return_sn in escrow._return_sns() and escrow.seller_return_refund < 0)
                for escrow in released
            )
        if escrows.filtered(lambda escrow: escrow.state == 'skipped'):
            return False
        store = origin_sudo.omni_store_id
        return bool(store and store.shopee_escrow_sync_enabled and store.shopee_escrow_start_date)

    def _shopee_needs_rraoc_escrow_wait_alert(self):
        self.ensure_one()
        origin = self.omni_return_origin_id
        return (
            not self._shopee_credit_note_wait_blocker(manual=True)
            and self._shopee_rraoc_waits_for_escrow(origin)
            # sudo: the backlog user may lack escrow access. Check releases only on this return's origin.
            and not origin.sudo().omni_shopee_escrow_ids.filtered('release_time')
        )

    def _shopee_rraoc_alert_user(self):
        """The first candidate able to create the credit note, else a valid accounting manager, else nobody."""
        self.ensure_one()
        # sudo: the backlog user may lack access to the origin's store, its alert recipients and group members.
        origin = self.omni_return_origin_id.sudo()
        store = origin.omni_store_id
        # sudo: read only the return's company and salesperson to choose who to notify.
        returned = self.sudo()
        company = returned.company_id
        # sudo: accountants need not have access to group members.
        managers = self.env.ref('account.group_account_manager').sudo().all_user_ids
        for user in [*store.alert_user_ids, *returned.user_id, *origin.user_id, *store.user_id, *managers]:
            if (user.active and not user.share and company in user.company_ids
                    and user.has_group('account.group_account_user')
                    # the company is pinned: the cron may run with several companies
                    and self.with_user(user.id).with_context(allowed_company_ids=[company.id]).has_access('read')):
                return self.env['res.users'].browse(user.id)
        return self.env['res.users']

    def _shopee_close_rraoc_escrow_wait_alert(self):
        if not self:
            return
        # sudo: the user posting the refund may lack access to wait alerts assigned to other users.
        alerts = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'sale.order'), ('res_id', 'in', self.ids),
            ('omni_alert_key', '=', RRAOC_ESCROW_WAIT_ALERT_KEY),
        ])
        if alerts:
            alerts.action_feedback()

    def _shopee_credit_note_wait_blocker(self, manual=False):  # pylint: disable=too-many-return-statements
        self.ensure_one()
        origin = self.omni_return_origin_id
        if not self._shopee_is_return():
            return self.env._('This is not a Shopee return order.')
        if not manual and self.omni_shopee_return_quantity_hold:
            return self._fields['omni_shopee_return_quantity_hold']._description_string(self.env)
        if not manual and (not origin.omni_store_id
                           or not origin.omni_store_id._shopee_payment_settings()['auto_credit_note']):
            return self.env._('Automatic credit note creation is disabled.')
        if not self._shopee_refund_settled():
            return self.env._('Shopee has not finalized the refund (status %s, no released escrow deducting the '
                              'refund yet).',
                              self.omni_shopee_return_status or '-')
        if self.state != 'sale':
            return self.env._('The return order is not confirmed yet.')
        if not origin.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice' and m.state == 'posted'):
            return self.env._('The original order has no posted invoice yet.')
        if self.invoice_ids.filtered(lambda m: m.move_type == 'out_refund' and m.state != 'cancel'):
            return self.env._('The return order already has a credit note.')
        if (not manual and self.omni_shopee_return_refund_type == 'RRAOC'
                and self._shopee_rraoc_waits_for_escrow(origin)):
            return self.env._(
                "Wait for the original order's Shopee escrow to settle before issuing the credit note.")
        lines = self.order_line.filtered(lambda line: not line.display_type)
        if any(line.product_uom_id.compare(line.qty_to_invoice, line.product_uom_qty) for line in lines):
            if self._shopee_goods_expected():
                return self.env._('Returned goods have not all been received: cannot issue a credit note for '
                                  'every line yet.')
            return self.env._('No goods returned but the product is invoiced on delivered quantities: create the '
                              'credit note manually.')
        return False

    def _shopee_lock_order(self):
        """True when the row lock was taken; False when another transaction holds it."""
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute('SELECT id FROM sale_order WHERE id = %s FOR UPDATE NOWAIT', [self.id])
        except psycopg2.errors.LockNotAvailable:
            return False
        self.invalidate_recordset()
        return True

    def _shopee_credit_note_ready(self, manual=False):
        if self._shopee_credit_note_wait_blocker(manual):
            return False
        if not manual:
            mismatch = self._shopee_refund_mismatch_blocker()
            if mismatch:
                # not a waiting state: raised so _shopee_credit_note_safely schedules the to-do
                raise UserError(mismatch)
        if self._shopee_credit_note_blocker(manual):
            return False
        return True

    def _shopee_create_return_credit_note(self, manual=False):
        self.ensure_one()
        if not self._shopee_credit_note_ready(manual):
            return False
        if not self._shopee_lock_order():
            return False  # another trigger is creating it; the backlog covers a failure there
        if not self._shopee_credit_note_ready(manual):  # re-check after the lock
            return False
        refund = self._create_invoices(final=True)
        expected = self.order_line.filtered(lambda line: not line.display_type)
        if refund.move_type != 'out_refund' or set(refund.invoice_line_ids.sale_line_ids.ids) != set(expected.ids):
            raise UserError(self.env._('The credit note for return order %s has missing lines.',
                            self.omni_shopee_return_sn))
        # the shop's day, as every Shopee accounting date: not the timezone of whoever runs the job
        integration = self.omni_return_origin_id.omni_store_id
        refund.invoice_date = (integration._shopee_local_date(fields.Datetime.now()) if integration
                               else fields.Date.context_today(self))
        self._shopee_mark_credit_note(refund)
        refund.action_post()  # trigger (e) re-evaluates the origin's escrows (sudo, isolated)
        self.activity_ids.filtered(
            lambda activity: activity.omni_alert_key == 'shopee_credit_note_creation_error'
        ).action_feedback()
        self._shopee_close_rraoc_escrow_wait_alert()
        return refund.with_env(self.env)

    def _shopee_mark_credit_note(self, refund):
        """Goods back: a sales return. No goods: a price allowance, the customer keeps the goods. Each kind has
        its own optional deduction account on the store for the revenue lines; empty keeps the product income
        account (chief accountant, 2026-10-09)."""
        self.ensure_one()
        integration = self.omni_return_origin_id.omni_store_id
        settings = integration._shopee_payment_settings() if integration else {}
        if self._shopee_goods_expected():
            reason = self.env._('Sales returns - return order %s', self.omni_shopee_return_sn)
            account = settings.get('return_goods_account')
        else:
            reason = self.env._('Sales allowance - customer keeps goods, return order %s', self.omni_shopee_return_sn)
            account = settings.get('return_allowance_account')
        if account:
            refund.invoice_line_ids.filtered(
                lambda line: line.display_type == 'product' and line.sale_line_ids).account_id = account
        refund.write({'ref': reason, 'narration': reason})

    def _shopee_credit_note_safely(self):
        """Trigger wrapper: business errors isolated, transient errors propagate (spec §5.1, T4)."""
        for order in self:
            try:
                with self.env.cr.savepoint():
                    order._shopee_create_return_credit_note()
            except BUSINESS_ERRORS as ex:
                self.env['omni.store']._omni_reraise_if_transient(ex)
                _logger.warning('Shopee return %s: credit note failed [%s]', order.id, type(ex).__name__)
                summary = self.env._('Shopee Return Credit Note Creation Error: %s', order.omni_shopee_return_sn)
                reason = str(ex.args[0] if ex.args else ex)
                # the reason is plain text: escaped, or the note's sanitizer drops what looks like a tag (<Account>)
                note = plaintext2html(reason)
                # every trigger retries it (backlog cron, escrow sync, origin invoice): one open to-do is enough,
                # but it must carry the latest reason, not the one the operator may already have fixed
                todo = order.activity_ids.filtered(
                    lambda activity: activity.omni_alert_key == 'shopee_credit_note_creation_error')[:1]
                if todo:
                    if ' '.join(html2plaintext(todo.note or '').split()) != ' '.join(reason.split()):
                        todo.note = note
                    continue
                order.activity_schedule(
                    'mail.mail_activity_data_todo',
                    summary=summary,
                    omni_alert_key='shopee_credit_note_creation_error',
                    note=note,
                    user_id=order.user_id.id or self.env.user.id,
                )

    def action_shopee_create_credit_note(self):
        """Create and open a credit note, explaining any unmet requirement."""
        self.ensure_one()
        if not self.env.su and not self.env.user.has_group('account.group_account_user'):
            raise AccessError(self.env._('Accounting permissions are required to create Shopee credit notes.'))
        self.check_access('read')
        blocker = self._shopee_credit_note_blocker(manual=True)
        if blocker:
            raise UserError(blocker)
        refund = self._shopee_create_return_credit_note(manual=True)
        if not refund:
            raise UserError(self.env._('The return order is being processed in another transaction; try again '
                                       'later.'))
        self._shopee_set_quantity_hold(False)
        return {'type': 'ir.actions.act_window', 'res_model': 'account.move', 'res_id': refund.id,
                'view_mode': 'form'}

    def action_view_shopee_escrow(self):
        """Open escrow records for this sale under the caller's accounting access."""
        self.ensure_one()
        self.check_access('read')
        return {
            'type': 'ir.actions.act_window', 'name': self.env._('Shopee Escrow'),
            'res_model': 'omni.shopee.escrow', 'view_mode': 'list,form',
            'domain': [('order_id', '=', self.id)],
        }

    def action_shopee_fetch_escrow(self):
        """Refresh through the caller's store access; never supply a release timestamp."""
        if not (self.env.user.has_group('omni_core.group_omni_user')
                and self.env.user.has_group('account.group_account_user')):
            raise AccessError(self.env._('Omnichannel and accounting permissions are required to fetch escrow.'))
        self.check_access('read')
        self.omni_store_id.check_access('read')
        for order in self.filtered(lambda order: order.omni_store_id.channel == 'shopee'):
            order.omni_store_id._shopee_sync_escrow(order._omni_to_external(order.omni_store_id))
        return True

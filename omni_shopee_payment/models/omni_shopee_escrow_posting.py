# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,consider-merging-classes-inherited
# pylint: disable=too-many-return-statements,too-many-branches,too-many-locals
"""Shopee escrow settlement posting, post-release return checks, and manager actions."""
from odoo import fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .omni_shopee_escrow import _POST_GRANT


class ShopeeEscrow(models.Model):
    """Extend omni.shopee.escrow with settlement posting and manager workflow actions."""

    _inherit = 'omni.shopee.escrow'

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
        for line, (_vals, move_line) in zip(self._with_synced_write().line_ids, pairs):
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
        self.with_context(omni_escrow_post_grant=_POST_GRANT)._write_synced(dict(vals, state='posted'))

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
        # A late return may be absent from the release payload. Post its note with the caller's permissions,
        # skipping when an accounting-only user settles without sale.order write ACL: recent returns fall
        # back to the backlog cron, while older ones (>90 days) can be created manually.
        deferred = self._uncredited_return_orders().filtered(
            lambda order: order.omni_shopee_return_refund_type == 'RRAOC')
        if deferred and self.env['sale.order'].has_access('write'):
            deferred.with_env(self.env)._shopee_credit_note_safely()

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
            escrow._write_synced({
                'state': 'ready' if escrow.release_time else 'pending', 'review_reason': False,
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
            escrow._write_synced({'state': 'skipped', 'skip_reason': 'manual', 'review_reason': reason})
            escrow.message_post(body=self.env._('Marked as handled manually: %s', reason))

    def action_reopen(self):
        """Let accounting managers reopen manually skipped records."""
        self._check_manager()
        self.check_access('write')
        for escrow in self.filtered(lambda e: e.state == 'skipped' and e.skip_reason == 'manual').sorted('id'):
            escrow._lock_row()
            if escrow.state != 'skipped' or escrow.skip_reason != 'manual':
                continue
            escrow._write_synced({
                'state': 'ready' if escrow.release_time else 'pending', 'skip_reason': False,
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

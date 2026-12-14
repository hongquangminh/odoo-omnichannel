# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""The settlement itself: bill, refund entry, one reconciliation, Checks A and B, variance entry, record."""

from odoo import models
from odoo.exceptions import UserError
from odoo.fields import Command

from ..const import INVOICE_FEE_TYPES


def _sign(value):
    return (value > 0) - (value < 0)


class ShopeeFeeInvoiceSettleCore(models.Model):
    """Steps 4-9 of the atomic settlement, in the transaction opened by the job shell."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    def _reconcile_capturing(self, lines):
        """Reconcile and return exactly the partials this call created (same idea as Phase 7)."""
        def partials():
            lines.invalidate_recordset(['matched_debit_ids', 'matched_credit_ids'])
            return lines.matched_debit_ids | lines.matched_credit_ids
        before = partials()
        unreconciled = lines.filtered(lambda line: not line.reconciled)
        if unreconciled:
            unreconciled.reconcile()
        return partials() - before

    # -- checks (steps 6 and 8) ------------------------------------------------------------------------
    def _assert_check_a(self, lines, variance):
        """Before the variance entry: the residuals of the participating set add up to ``-V`` and every one of
        them has the sign of ``-V``. Not "exactly one open line": debit 100 x3 against credit 50 leaves 50, 100,
        100."""
        currency = self.company_id.currency_id
        lines.invalidate_recordset(['amount_residual', 'reconciled'])
        expected = -variance
        total = sum(lines.mapped('amount_residual'))
        if currency.compare_amounts(total, expected):
            raise UserError(self.env._('Check A: the open balance %(total)s differs from -V = %(expected)s.',
                                       total=total, expected=expected))
        want = _sign(expected)
        for line in lines:
            if not currency.is_zero(line.amount_residual) and _sign(line.amount_residual) != want:
                raise UserError(self.env._('Check A: line %(line)s has an open balance of the opposite sign.',
                                           line=line.display_name))

    def _assert_check_b(self, lines, variance, resolution):
        """After the variance entry: with ``none`` / ``rounding`` / ``write_off`` every line is reconciled and the
        sum is zero; with ``carry_over`` the condition of Check A still holds."""
        if resolution == 'carry_over':
            return self._assert_check_a(lines, variance)
        currency = self.company_id.currency_id
        lines.invalidate_recordset(['amount_residual', 'reconciled'])
        open_lines = lines.filtered(lambda line: not line.reconciled)
        if open_lines or not currency.is_zero(sum(lines.mapped('amount_residual'))):
            raise UserError(self.env._('Check B: lines are not fully reconciled: %(lines)s.',
                                       lines=', '.join(open_lines.mapped('display_name'))))
        return None

    # -- the fees Shopee gave back ---------------------------------------------------------------------
    def _create_refund_move(self, partner):
        """Debit refund account ``R`` / credit clearing, one line per item with ``refund_amount > 0``
        (``refund_only`` items included). Empty recordset when nothing was given back."""
        self.ensure_one()
        store = self.store_id
        settings = store._shopee_invoice_settings()
        clearing = store._shopee_payment_settings()['fee_clearing_account']
        currency = self.company_id.currency_id
        items = self.item_ids.filtered(lambda item: currency.compare_amounts(item.refund_amount, 0.0) > 0).sorted(
            lambda item: (item.order_sn, item.fee_type))
        if not items:
            return self.env['account.move']
        labels = dict(INVOICE_FEE_TYPES)
        total = currency.round(sum(items.mapped('refund_amount')))
        ref = self.env._('Shopee fee refund for invoice %(name)s', name=self.name)
        line_vals = [Command.create({
            'account_id': clearing.id, 'partner_id': partner.id, 'credit': item.refund_amount,
            'name': self.env._('%(order)s refund of %(fee)s', order=item.order_sn, fee=labels[item.fee_type]),
        }) for item in items]
        line_vals.append(Command.create({
            'account_id': store._shopee_invoice_refund_account().id, 'partner_id': partner.id, 'name': ref,
            'debit': total}))
        move = self.env['account.move'].with_company(self.company_id).create({
            'move_type': 'entry', 'journal_id': settings['misc_journal'].id, 'date': self.accounting_date,
            'ref': ref, 'line_ids': line_vals})
        move._post(soft=False)
        return move

    def _assert_refund_move(self, move, refund_total, partner):
        store = self.store_id
        currency = self.company_id.currency_id
        clearing = store._shopee_payment_settings()['fee_clearing_account']
        credit_lines = move.line_ids.filtered(lambda line: line.account_id == clearing)
        debits = move.line_ids - credit_lines
        if move.state != 'posted' or move.journal_id != store._shopee_invoice_settings()['misc_journal']:
            raise UserError(self.env._('The refund entry %(move)s has the wrong state or journal.',
                                       move=move.display_name))
        if move.line_ids.account_id & store._shopee_invoice_isolated_accounts():
            raise UserError(self.env._('The refund entry must not use the Shopee wallet accounts.'))
        if (credit_lines.filtered(lambda line: line.debit or line.partner_id != partner)
                or currency.compare_amounts(sum(credit_lines.mapped('credit')), refund_total)
                or len(debits) != 1 or debits.account_id != store._shopee_invoice_refund_account()
                or currency.compare_amounts(debits.debit, refund_total)):
            raise UserError(self.env._('The refund entry %(move)s has the wrong direction or amount.',
                                       move=move.display_name))

    # -- variance entry --------------------------------------------------------------------------------
    def _create_writeoff_move(self, variance, partner):
        """``V > 0``: Shopee billed more than Odoo holds, the residual is credit (bill or refund entry):
        debit clearing ``V`` / credit adjustment ``V``. ``V < 0``: the opposite."""
        self.ensure_one()
        store = self.store_id
        payment = store._shopee_payment_settings()
        amount = self.company_id.currency_id.round(abs(variance))
        if self.confirmed_resolution == 'rounding':
            label = self.env._('Rounding variance of invoice %(name)s', name=self.name)
        else:
            label = self.env._('Variance of invoice %(name)s: %(reason)s', name=self.name,
                               reason=self.confirmed_reason or '')
        clearing = {'account_id': payment['fee_clearing_account'].id, 'partner_id': partner.id, 'name': label}
        adjustment = {'account_id': payment['adjustment_account'].id, 'name': label}
        if variance > 0:
            clearing['debit'], adjustment['credit'] = amount, amount
        else:
            clearing['credit'], adjustment['debit'] = amount, amount
        move = self.env['account.move'].with_company(self.company_id).create({
            'move_type': 'entry', 'journal_id': store._shopee_invoice_settings()['misc_journal'].id,
            'date': self.accounting_date, 'ref': label,
            'line_ids': [Command.create(clearing), Command.create(adjustment)]})
        move._post(soft=False)
        return move

    def _assert_writeoff_move(self, move, variance, partner):
        store = self.store_id
        payment = store._shopee_payment_settings()
        clearing, adjustment = payment['fee_clearing_account'], payment['adjustment_account']
        accounts = move.line_ids.account_id
        if move.state != 'posted' or accounts != clearing | adjustment or len(move.line_ids) != 2:
            raise UserError(self.env._('The variance entry %(move)s has the wrong structure.',
                                       move=move.display_name))
        if accounts & store._shopee_invoice_isolated_accounts():
            raise UserError(self.env._('The variance entry must not use the Shopee wallet accounts.'))
        clearing_line = move.line_ids.filtered(lambda line: line.account_id == clearing)
        amount = self.company_id.currency_id.round(abs(variance))
        expected = (amount, 0.0) if variance > 0 else (0.0, amount)
        if clearing_line.partner_id != partner or (clearing_line.debit, clearing_line.credit) != expected:
            raise UserError(self.env._('The variance entry %(move)s has the wrong direction or amount.',
                                       move=move.display_name))

    # -- the settlement (steps 4-9) --------------------------------------------------------------------
    # pylint: disable-next=too-many-locals
    def _settle_atomic(self):
        figures = super()._settle_atomic()          # actor, locks, state, digest: all checked before any write
        if figures is None:
            return None
        # Settings are read with the actor's own rights (company check); only then the writes are elevated.
        payment = self.store_id._shopee_payment_settings()
        clearing, partner = payment['fee_clearing_account'], payment['vendor_partner']
        # The accounting entries below are the settlement's own: the actor was verified as manager of the
        # invoice's company by _check_job_actor and the base _settle_atomic, so the technical writes are internal.
        inv = self._sudo_internal()
        currency = inv.company_id.currency_id
        variance = figures['V']
        resolution = inv.confirmed_resolution
        bill = inv.bill_id
        # 4. check the bill, post it, check it again before anything is reconciled
        inv._shopee_invoice_assert_bill(bill)
        if bill.state == 'draft':
            bill._post(soft=False)
        elif bill.state == 'posted':
            inv.message_post(body=self.env._('Bill %(bill)s was posted outside the flow and still matches the XML '
                                             'invoice: the settlement continues.', bill=bill.display_name))
        else:
            raise UserError(self.env._('Bill %(bill)s is in state %(state)s.', bill=bill.display_name,
                                       state=bill.state))
        inv._shopee_invoice_assert_bill(bill)
        # 4b. the fees Shopee gave back
        refund = inv.env['account.move']
        if not currency.is_zero(figures['R']):
            refund = inv._create_refund_move(partner)
            inv._assert_refund_move(refund, figures['R'], partner)
        # 5. one reconciliation of the whole participating set
        payable = bill.line_ids.filtered(lambda line: line.display_type == 'payment_term')
        participating = (inv.env['account.move.line'].browse(figures['lines'].move_line_id.ids) | payable
                         | refund.line_ids.filtered(lambda line: line.account_id == clearing))
        partners = participating.partner_id.commercial_partner_id
        if len(partners) != 1:
            raise UserError(self.env._('The reconciled lines must belong to one partner, found: %(partners)s.',
                                       partners=', '.join(partners.mapped('display_name'))))
        created = inv._reconcile_capturing(participating)
        # 6. Check A
        inv._assert_check_a(participating, variance)
        # 7. the remaining variance
        writeoff = inv.env['account.move']
        if resolution in ('rounding', 'write_off'):
            if currency.is_zero(variance):
                raise UserError(self.env._('There is no variance to post.'))
            writeoff = inv._create_writeoff_move(variance, partner)
            inv._assert_writeoff_move(writeoff, variance, partner)
            participating |= writeoff.line_ids.filtered(lambda line: line.account_id == clearing)
            created |= inv._reconcile_capturing(participating.filtered(lambda line: not line.reconciled))
        elif resolution == 'none' and not currency.is_zero(variance):
            raise UserError(self.env._('The resolution is "no variance" but the variance is %(variance)s.',
                                       variance=currency.format(variance)))
        # 8. Check B
        inv._assert_check_b(participating, variance, resolution)
        # 9. the settlement record
        touched = created.debit_move_id | created.credit_move_id
        inv.env['omni.shopee.fee.invoice.settlement'].create({
            'invoice_id': inv.id, 'bill_id': bill.id, 'partial_ids': [Command.set(created.ids)],
            'partial_snapshot': [{'id': partial.id, 'debit_move_id': partial.debit_move_id.id,
                                  'credit_move_id': partial.credit_move_id.id, 'amount': partial.amount}
                                 for partial in created],
            'move_line_ids': [Command.set(touched.ids)], 'candidate_digest': figures['digest'],
            'resolution': resolution, 'variance_total': variance, 'refund_total': figures['R'],
            'type_variances': figures['type_variances'], 'residual_amount': -variance,
            'refund_move_id': refund.id or False, 'writeoff_move_id': writeoff.id or False,
            'reason': inv.confirmed_reason})
        inv.write({'state': 'settled', 'settle_error': False})
        # residual_amount stays -V; what is left open is only the carried-over variance
        left_open = -variance if resolution == 'carry_over' else 0
        label = dict(inv._fields['confirmed_resolution']._description_selection(inv.env))[resolution]
        message = self.env._(
            'Invoice %(name)s settled: %(partials)s reconciliations, fees refunded %(refund)s, variance handling '
            '"%(resolution)s", open balance %(residual)s.', name=inv.name, partials=len(created),
            refund=currency.format(figures['R']), resolution=label, residual=currency.format(left_open))
        inv.message_post(body=message)
        bill.message_post(body=message)
        return figures

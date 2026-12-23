# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Calculate itemised invoice amounts from the escrow ledger."""

import hashlib
from collections import Counter, defaultdict
from datetime import timedelta

from markupsafe import Markup, escape
from psycopg2.extras import execute_values

from odoo import api, fields, models
from odoo.exceptions import UserError

from odoo.tools.translate import LazyTranslate

from ..const import INVOICE_FEE_TYPES, ITEM_STATUSES
from .omni_shopee_fee_invoice_itemised import ITEM_PAGE_SIZE

_lt = LazyTranslate(__name__)
REASON_LABELS = {
    'no_escrow': _lt('No escrow in Odoo'),
    'before_start': _lt('Released before escrow synchronisation started'),
    'no_fee_line': _lt('Escrow has no line for this fee type'),
    'unlinked': _lt('Fee line not linked to a journal item'),
    'reconciled': _lt('Fee line already reconciled'),
    'other': _lt('Clearing account, partner, currency or posting status differs'),
    'escrow_ready': _lt('Escrow ready for reconciliation'),
    'escrow_to_review': _lt('Escrow needs review'),
    'escrow_pending': _lt('Escrow pending'),
    'escrow_skipped': _lt('Escrow skipped'),
}


def _json_safe(val):
    if isinstance(val, (list, tuple)):
        return [_json_safe(x) for x in val]
    if isinstance(val, set):
        return sorted(_json_safe(x) for x in val)
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    return val


class ShopeeFeeInvoiceExpected(models.Model):
    """Compute expected fees and diagnostics from the escrow and wallet ledger."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    warnings_text = fields.Text(compute='_compute_warnings_and_diagnostics')
    diagnostics_html = fields.Html(compute='_compute_warnings_and_diagnostics', sanitize=False)
    diagnostics_data = fields.Json(copy=False)
    diagnostics_key = fields.Char(copy=False)

    def _diagnostics_input_key(self):
        self.ensure_one()
        fee_types = ','.join(sorted(self.line_ids.filtered('fee_type').mapped('fee_type')))
        return f'{self.store_id.id}|{self.period_from}|{self.period_to}|{self.items_digest}|{fee_types}'

    # -- candidates (§5.2) ---------------------------------------------------------------------------
    def _billed_pairs(self):
        """Return positive billed amounts by order and fee type."""
        self.ensure_one()
        self.env['omni.shopee.fee.invoice.item'].flush_model()
        self.env.cr.execute("""
            SELECT order_sn, fee_type, billed_amount FROM omni_shopee_fee_invoice_item
             WHERE invoice_id = %s AND billed_amount > 0
        """, [self.id])
        return {(order_sn, fee_type): billed for order_sn, fee_type, billed in self.env.cr.fetchall()}

    def _candidate_domain(self, order_sns, fee_types):
        self.ensure_one()
        settings = self.store_id._shopee_payment_settings()
        return [
            ('fee_type', 'in', fee_types),
            ('move_line_id', '!=', False),
            ('escrow_id.order_sn', 'in', order_sns),
            ('escrow_id.state', '=', 'posted'),
            ('escrow_id.store_id', '=', self.store_id.id),
            ('move_line_id.company_id', '=', self.company_id.id),
            ('move_line_id.parent_state', '=', 'posted'),
            ('move_line_id.account_id', '=', settings['fee_clearing_account'].id),
            ('move_line_id.partner_id.commercial_partner_id', '=',
             settings['vendor_partner'].commercial_partner_id.id),
            ('move_line_id.currency_id', '=', self.company_id.currency_id.id),
            ('move_line_id.matched_debit_ids', '=', False),
            ('move_line_id.matched_credit_ids', '=', False),
        ]

    def _candidate_lines(self, pairs=None):
        """Fee lines this invoice settles: for every listed ``(order_sn, fee_type)`` with a positive part, the
        linked, untouched journal items on the clearing account of posted escrows of that order (D5, E2). No
        period filter. A touched line is never a candidate (D8)."""
        self.ensure_one()
        pairs = self._billed_pairs() if pairs is None else pairs
        escrow_model = self.env['omni.shopee.escrow.line']
        if not pairs:
            return escrow_model
        order_sns = sorted({order_sn for order_sn, _fee in pairs})
        fee_types = sorted({fee_type for _sn, fee_type in pairs})
        lines = escrow_model.search(self._candidate_domain(order_sns, fee_types))
        lines.mapped('escrow_id.order_sn')                      # one prefetch each for the filter and the sort
        lines.mapped('move_line_id.balance')
        lines = lines.filtered(lambda line: (line.escrow_id.order_sn, line.fee_type) in pairs)
        return lines.sorted(key=lambda line: (str(line.escrow_id.release_time or ''), line.id))

    def _lines_digest(self, lines):
        """Identity + balance of every candidate journal item, joined to the digest of the itemised list
        (§4.2, §5.4 step 3): a changed set is detected even when the total is unchanged."""
        rows = sorted((line.move_line_id.id, line.move_line_id.balance) for line in lines)
        text = (self.items_digest or '') + ';' + ';'.join(f'{item_id}:{balance:.2f}' for item_id, balance in rows)
        return hashlib.sha256(text.encode()).hexdigest()

    def _settlement_figures(self):
        """Per type ``G_T`` (XML), ``B_T`` / ``R_T`` (list), ``D_T`` (candidates), ``V_T = B_T − D_T``; totals
        ``D``, ``G``, ``R`` and ``V = G + R − D`` (= Σ V_T while the list equals the XML), in company currency."""
        self.ensure_one()
        currency = self.company_id.currency_id
        pairs = self._billed_pairs()
        lines = self._candidate_lines(pairs)
        by_pair = defaultdict(float)
        for line in lines:
            by_pair[(line.escrow_id.order_sn, line.fee_type)] += line.move_line_id.balance
        sums = self._itemised_type_sums()
        types = self._fee_types()
        expected = {fee_type: currency.round(sum(amount for (_sn, fee), amount in by_pair.items() if fee == fee_type))
                    for fee_type in types}
        billed = {fee_type: currency.round(sums.get(fee_type, (0.0, 0.0))[0]) for fee_type in types}
        refunds = {fee_type: currency.round(sums.get(fee_type, (0.0, 0.0))[1]) for fee_type in types}
        type_variances = {fee_type: currency.round(billed[fee_type] - expected[fee_type]) for fee_type in types}
        total_d = currency.round(sum(expected.values()))
        total_r = currency.round(sum(refunds.values()))
        return {
            'lines': lines, 'pairs': pairs, 'by_pair': dict(by_pair), 'expected': expected, 'billed': billed,
            'refunds': refunds, 'D': total_d, 'G': self.amount_total, 'R': total_r,
            'V': currency.round(self.amount_total + total_r - total_d), 'type_variances': type_variances,
            'digest': self._lines_digest(lines), 'count': len(lines),
        }

    def _own_account_types(self):
        """Fee types posted on a per-type account: those lines are not on the clearing account (§5.2c)."""
        self.ensure_one()
        integration = self.store_id
        clearing = integration._shopee_payment_settings()['fee_clearing_account']
        return [fee_type for fee_type in self._fee_types()
                if integration._shopee_fee_account(fee_type) != clearing]

    def _store_expected(self, figures):
        """Write ``D_T`` / ``V_T`` on the lines, ``D`` / ``V`` on the invoice and the result of every item (draft /
        billed; the confirmation takes the same snapshot, §4.2). Items: SQL pages (P12)."""
        self.ensure_one()
        self._check_accountant()
        self.check_access('write')
        line_commands = [
            (1, line.id, {
                'expected_amount': figures['expected'].get(line.fee_type, 0.0),
                'variance': figures['type_variances'].get(line.fee_type, 0.0),
            })
            for line in self.line_ids.filtered('fee_type')
        ]
        # Persist protected results on the invoice after its accounting and company checks.
        self._sudo_internal().write({
            'expected_total': figures['D'],
            'variance_total': figures['V'],
            'line_ids': line_commands,
        })
        self._store_item_results(figures['by_pair'])
        self._store_diagnostics(figures['lines'])

    def _store_diagnostics(self, candidates):
        self.ensure_one()
        if not self.items_digest:
            return
        # Persist protected results on the invoice after its accounting and company checks.
        self._sudo_internal().write({
            'diagnostics_data': _json_safe(self._diagnostics(candidates)),
            'diagnostics_key': self._diagnostics_input_key(),
        })

    def _store_item_results(self, by_pair):  # pylint: disable=too-many-locals
        self.ensure_one()
        currency = self.company_id.currency_id
        item_model = self.env['omni.shopee.fee.invoice.item']
        item_model.flush_model()
        self.env.cr.execute('SELECT id, order_sn, fee_type, billed_amount FROM omni_shopee_fee_invoice_item '
                            'WHERE invoice_id = %s', [self.id])
        items = self.env.cr.fetchall()
        escrows = self.env['omni.shopee.escrow'].search_read(
            [('store_id', '=', self.store_id.id), ('order_sn', 'in', list({row[1] for row in items}))],
            ['order_sn', 'state'], order='id')
        escrow_of = {}
        for escrow in escrows:
            if escrow['order_sn'] not in escrow_of or escrow['state'] == 'posted':
                escrow_of[escrow['order_sn']] = escrow['id']
        values = []
        for item_id, order_sn, fee_type, billed in items:
            if currency.compare_amounts(billed or 0.0, 0.0) <= 0:
                amount, status = 0.0, 'refund_only'
            elif (order_sn, fee_type) not in by_pair:
                amount, status = 0.0, 'missing_in_odoo'
            else:
                amount = by_pair[(order_sn, fee_type)]
                status = 'amount_mismatch' if currency.compare_amounts(amount, billed) else 'match'
            values.append((item_id, amount, status, escrow_of.get(order_sn), self.id))
        for start in range(0, len(values), ITEM_PAGE_SIZE):
            execute_values(
                self.env.cr, """
                UPDATE omni_shopee_fee_invoice_item AS item
                   SET odoo_amount = v.amount, status = v.status, escrow_id = v.escrow
                  FROM (VALUES %s) AS v(id, amount, status, escrow, invoice_id)
                 WHERE item.id = v.id AND item.invoice_id = v.invoice_id
            """, values[start:start + ITEM_PAGE_SIZE], template='(%s, %s::numeric, %s::varchar, %s::integer, %s)',
                page_size=ITEM_PAGE_SIZE,
            )
        item_model.invalidate_model(['odoo_amount', 'status', 'escrow_id'])

    def action_recompute(self):
        """Refresh the escrow and wallet reconciliation snapshot."""
        self._check_accountant()
        self.check_access('write')
        for invoice in self.sorted('id'):
            invoice.lock_for_update()
            invoice.invalidate_recordset()
            if invoice.state not in ('draft', 'billed'):
                raise UserError(self.env._('Only draft or billed invoices can be recomputed.'))
            invoice._check_itemised()
            invoice._store_expected(invoice._settlement_figures())
        return True

    def _import_itemised(self, content, filename=None):
        self.ensure_one()
        self._check_accountant()
        self.check_access('write')
        with self.env.cr.savepoint():
            self.lock_for_update()
            self.invalidate_recordset()
            result = super()._import_itemised(content, filename)
            self._store_expected(self._settlement_figures())
        return result

    # -- diagnostics (§5.2 a-e) ----------------------------------------------------------------------
    def _period_bounds_utc(self):
        """Naive-UTC ``[start, end)`` of ``[period_from, period_to]`` in the shop's timezone, or ``None``."""
        self.ensure_one()
        if not (self.period_from and self.period_to) or self.period_to < self.period_from:
            return None
        integration = self.store_id
        return (integration._shopee_day_start_utc(self.period_from),
                integration._shopee_day_start_utc(self.period_to + timedelta(days=1)))

    def _diagnostics(self, candidates=None):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        """Why Odoo's number differs from the list. Information only: nothing here changes an amount."""
        self.ensure_one()
        integration = self.store_id
        settings = integration._shopee_payment_settings()
        clearing = settings['fee_clearing_account']
        vendor = settings['vendor_partner'].commercial_partner_id
        types = self._fee_types()
        item_model = self.env['omni.shopee.fee.invoice.item']
        escrows_model = self.env['omni.shopee.escrow']
        escrow_model = self.env['omni.shopee.escrow.line']
        # (a) items by status, and why the missing ones are missing (P18)
        status_table = {status: (0, 0.0) for status, _label in ITEM_STATUSES}
        for status, count, billed in item_model._read_group(
                [('invoice_id', '=', self.id)], ['status'], ['__count', 'billed_amount:sum']):
            status_table[status or 'missing_in_odoo'] = (count, billed)
        missing = item_model.search([('invoice_id', '=', self.id), ('status', '=', 'missing_in_odoo')])
        escrows = escrows_model.search([
            ('store_id', '=', integration.id), ('order_sn', 'in', list(set(missing.mapped('order_sn')))),
        ], order='id')
        escrow_of = {}
        for escrow in escrows:
            if escrow.order_sn not in escrow_of or escrow.state == 'posted':
                escrow_of[escrow.order_sn] = escrow
        lines_of = defaultdict(lambda: escrow_model)
        for line in escrow_model.search([('escrow_id', 'in', escrows.ids), ('fee_type', 'in', types)]):
            lines_of[(line.escrow_id.id, line.fee_type)] |= line
        start = settings['escrow_start_date']
        reasons, review = defaultdict(lambda: [0, 0.0]), Counter()
        for item in missing:
            escrow = escrow_of.get(item.order_sn)
            if not escrow:
                reason = 'before_start' if start and item.date_last and item.date_last < start else 'no_escrow'
            elif escrow.state != 'posted':
                reason = f'escrow_{escrow.state}'
                if escrow.state == 'to_review':
                    review[(escrow.review_reason or '').strip()[:120]] += 1
            else:
                fee_lines = lines_of[(escrow.id, item.fee_type)]
                journal_items = fee_lines.move_line_id
                if not fee_lines:
                    reason = 'no_fee_line'
                elif not journal_items:
                    reason = 'unlinked'
                elif journal_items.matched_debit_ids or journal_items.matched_credit_ids:
                    reason = 'reconciled'
                else:
                    reason = 'other'
            reasons[reason][0] += 1
            reasons[reason][1] += item.billed_amount
        # (b) fees given back
        refunded = item_model.search([('invoice_id', '=', self.id), ('refund_amount', '>', 0)])
        refunds_by_type = defaultdict(float)
        for item in refunded:
            refunds_by_type[item.fee_type] += item.refund_amount
        booked = {(line.escrow_id.order_sn, line.fee_type) for line in escrow_model.search([
            ('escrow_id.store_id', '=', self.store_id.id), ('move_line_id', '!=', False),
            ('escrow_id.order_sn', 'in', list(set(refunded.mapped('order_sn')))), ('fee_type', 'in', types)])}
        refund_without_fee = len({item.order_sn for item in refunded if (item.order_sn, item.fee_type) not in booked})
        # (d) fee lines on the books, released in the period, of the invoice's types, not in the list
        listed = {(item['order_sn'], item['fee_type']) for item in item_model.search_read(
            [('invoice_id', '=', self.id)], ['order_sn', 'fee_type'])}
        candidates = self._candidate_lines() if candidates is None else candidates
        not_in_list = (0, 0.0)
        bounds = self._period_bounds_utc()
        if bounds:
            in_period = escrow_model.search_fetch([
                ('escrow_id.store_id', '=', self.store_id.id), ('escrow_id.state', '=', 'posted'),
                ('escrow_id.release_time', '>=', bounds[0]), ('escrow_id.release_time', '<', bounds[1]),
                ('fee_type', 'in', types), ('move_line_id', '!=', False),
                ('move_line_id.matched_debit_ids', '=', False), ('move_line_id.matched_credit_ids', '=', False)],
                ['escrow_id', 'fee_type', 'move_line_id'])
            outside = in_period.filtered(lambda line: (line.escrow_id.order_sn, line.fee_type) not in listed)
            not_in_list = (len(outside), sum(outside.move_line_id.mapped('balance')))
        # (e) balance of the clearing account of the Shopee partner, by group
        table = self._clearing_balance_table(clearing, vendor, types, candidates.move_line_id.ids)
        return {
            'status_table': status_table,
            'missing_reasons': {key: tuple(value) for key, value in reasons.items()},
            'to_review_reasons': dict(review),
            'refunds_by_type': dict(refunds_by_type),
            'refund_orders': len(set(refunded.mapped('order_sn'))),
            'refund_without_fee': refund_without_fee,
            'own_account_types': self._own_account_types(),
            'not_in_list': not_in_list,
            'balance_table': table,
        }

    def _clearing_balance_table(self, clearing, vendor, types, candidate_item_ids):
        """Balance of the vendor's clearing account by group, in one ``GROUP BY``: ``{group: (count, residual)}``.
        Each unreconciled journal item lands in the first group that fits: candidates, partly reconciled, no escrow
        fee line, a fee type of this invoice (``types``), other (shipping, another invoice's fee type)."""
        self.ensure_one()
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT bucket, COUNT(*), COALESCE(SUM(amount_residual), 0.0)
              FROM (
                SELECT aml.amount_residual,
                       CASE
                           WHEN aml.id = ANY(%s::int[]) THEN 'candidates'
                           WHEN EXISTS (SELECT 1 FROM account_partial_reconcile apr
                                         WHERE apr.debit_move_id = aml.id OR apr.credit_move_id = aml.id)
                               THEN 'partial'
                           WHEN sel.fee_type IS NULL THEN 'unlinked_items'
                           WHEN sel.fee_type = ANY(%s::varchar[]) THEN 'not_in_list'
                           ELSE 'other_fee'
                       END AS bucket
                  FROM account_move_line aml
                  JOIN res_partner rp ON rp.id = aml.partner_id
                  LEFT JOIN LATERAL (
                       SELECT el.fee_type FROM omni_shopee_escrow_line el
                        WHERE el.move_line_id = aml.id ORDER BY el.id DESC LIMIT 1
                  ) sel ON TRUE
                 WHERE aml.account_id = %s AND aml.company_id = %s AND aml.parent_state = 'posted'
                   AND rp.commercial_partner_id = %s AND NOT COALESCE(aml.reconciled, FALSE)
              ) AS items
             GROUP BY bucket
        """, [list(candidate_item_ids), list(types), clearing.id, self.company_id.id, vendor.id])
        return {bucket: (int(count), float(amount)) for bucket, count, amount in self.env.cr.fetchall()}

    @api.depends('state', 'period_from', 'period_to', 'line_ids.fee_type', 'items_digest', 'expected_total',
                 'store_id', 'diagnostics_key')
    def _compute_warnings_and_diagnostics(self):
        """Read diagnostics from snapshot taken with expected figures; warnings stay live."""
        for invoice in self:
            key_matches = bool(invoice.diagnostics_key and invoice.diagnostics_key == invoice._diagnostics_input_key())
            stale = bool(invoice.id and invoice.items_digest and not key_matches)
            diag = invoice.diagnostics_data if (invoice.items_digest and key_matches) else None
            invoice.warnings_text = invoice._warnings_text(diag, stale=stale)
            invoice.diagnostics_html = invoice._diagnostics_html(diag, stale=stale)

    def _warnings_text(self, diag, stale=False):
        notes = []
        if self.id and self.state in ('draft', 'billed'):
            if not (self.period_from and self.period_to):
                notes.append(self.env._('Set the fee period.'))
            if self.line_ids.filtered(lambda line: not line.fee_type):
                notes.append(self.env._('Choose a fee type for every invoice line before importing the itemised file.'))
            if not self.items_digest:
                notes.append(self.env._('Upload the itemised file before creating the bill.'))
            elif stale:
                notes.append(self.env._('Escrow and wallet reconciliation is out of date. Recompute to refresh it.'))
            elif diag:
                missing = diag['status_table'].get('missing_in_odoo', (0, 0.0))
                mismatch = diag['status_table'].get('amount_mismatch', (0, 0.0))
                if missing[0]:
                    notes.append(self.env._(
                        '%(count)s itemised rows (%(amount)s) are missing in Odoo. '
                        'See escrow and wallet reconciliation.',
                        count=missing[0], amount=f'{missing[1]:,.0f}'))
                if mismatch[0]:
                    notes.append(self.env._('%(count)s itemised rows differ from Odoo.', count=mismatch[0]))
                if diag.get('refund_without_fee'):
                    notes.append(self.env._('%(count)s orders have a refund without an original fee in Odoo.',
                                            count=diag['refund_without_fee']))
        return '\n'.join(notes) or False

    def _diagnostics_html(self, diag, stale=False):
        """Render the saved escrow and wallet reconciliation snapshot."""
        if stale:
            return Markup('<p class="text-muted">%s</p>') % self.env._(
                'Escrow and wallet reconciliation is out of date. Recompute to refresh it.')
        if diag is None:
            return False
        statuses = dict(ITEM_STATUSES)
        fee_labels = dict(INVOICE_FEE_TYPES)
        groups = {
            'candidates': self.env._('Unreconciled invoice fee journal items'),
            'not_in_list': self.env._('Fees of the same type for orders outside the itemised file'),
            'other_fee': self.env._('Other fee types'),
            'unlinked_items': self.env._('Wallet adjustments and journal items not linked to escrow'),
            'partial': self.env._('Partially reconciled'),
        }

        def table(title, rows):
            body = Markup('').join(Markup('<tr><td>%s</td><td class="text-end">%s</td><td class="text-end">%s</td>'
                                          '</tr>') % (label, count, f'{amount:,.0f}') for label, count, amount in rows)
            return Markup('<table class="table table-sm"><tr><th>%s</th><th class="text-end">%s</th>'
                          '<th class="text-end">%s</th></tr>%s</table>') % (
                              title, self.env._('Count'), self.env._('Amount'), body)

        parts = [table(self.env._('Itemised rows by reconciliation status'),
                       [(self.env._(label), *diag['status_table'][key]) for key, label in statuses.items()])]
        if diag['missing_reasons']:
            parts.append(table(self.env._('Missing fee details'), [
                (self.env._(REASON_LABELS.get(key, _lt('Unavailable fee line'))), count, amount)
                for key, (count, amount) in sorted(diag['missing_reasons'].items())]))
        parts.append(table(self.env._('Shopee provisional payable account balance'), [
            (label, *diag['balance_table'].get(key, (0, 0.0))) for key, label in groups.items()]))
        notes = [self.env._('Needs review (%(count)s): %(reason)s', count=count, reason=reason)
                 for reason, count in diag['to_review_reasons'].items()]
        if diag['refunds_by_type']:
            detail = ', '.join(f'{self.env._(fee_labels[key])} {amount:,.0f}'
                               for key, amount in diag['refunds_by_type'].items())
            notes.append(self.env._(
                'Shopee fee refunds: %(detail)s across %(orders)s orders. %(without)s lack an original fee in Odoo.',
                detail=detail, orders=diag['refund_orders'], without=diag['refund_without_fee']))
        if diag['not_in_list'][0]:
            count, amount = diag['not_in_list']
            notes.append(self.env._(
                '%(count)s fees were released in the period for orders outside the itemised file (%(amount)s).',
                count=count, amount=f'{amount:,.0f}'))
        if diag['own_account_types']:
            notes.append(self.env._('Fee types posted to separate accounts: %(types)s.',
                                    types=', '.join(self.env._(fee_labels[key]) for key in diag['own_account_types'])))
        notes.append(self.env._('Escrow entries awaiting wallet payment do not have posted fee journal items.'))
        parts.append(Markup('<ul>%s</ul>') % Markup('').join(
            Markup('<li>%s</li>') % escape(note) for note in notes))
        return Markup('').join(parts)

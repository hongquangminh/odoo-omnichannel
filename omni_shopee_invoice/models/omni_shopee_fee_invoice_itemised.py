# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Validate, store and verify the itemised fee invoice file."""

import hashlib
from collections import defaultdict

from psycopg2.extras import execute_values

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..const import INVOICE_FEE_TYPES, MAX_ITEMISED_BYTES
from ..itemised_reader import ItemisedError, read_itemised_billing

ITEM_PAGE_SIZE = 2000


def _norm(value):
    return ' '.join((value or '').casefold().split())


def _same(left, right):
    return _norm(left) == _norm(right)


class ShopeeFeeInvoiceItemised(models.Model):
    """Link the validated itemised file and its aggregated rows to the invoice."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    itemised_attachment_id = fields.Many2one(
        'ir.attachment', string='Itemised File', ondelete='set null', index=True, copy=False)
    itemised_sha256 = fields.Char(copy=False)
    items_digest = fields.Char(copy=False)
    item_ids = fields.One2many('omni.shopee.fee.invoice.item', 'invoice_id', string='Itemised Rows')
    refund_total = fields.Monetary(string='Fee Refunds (R)', copy=False)
    item_count = fields.Integer(compute='_compute_item_count', string='Itemised Row Count')

    @api.depends('item_ids')
    def _compute_item_count(self):
        counts = dict(self.env['omni.shopee.fee.invoice.item']._read_group(
            [('invoice_id', 'in', self.ids)], ['invoice_id'], ['__count']))
        for invoice in self:
            invoice.item_count = counts.get(invoice._origin, 0)

    def _items_digest_now(self):
        """Fingerprint values stored in PostgreSQL, including changes made outside the ORM."""
        self.ensure_one()
        self.env['omni.shopee.fee.invoice.item'].flush_model()
        self.env.cr.execute("""
            SELECT order_sn, fee_type, billed_amount, refund_amount, line_count
              FROM omni_shopee_fee_invoice_item WHERE invoice_id = %s ORDER BY order_sn, fee_type
        """, [self.id])
        text = '\n'.join(f'{sn}|{fee}|{billed or 0:.2f}|{refund or 0:.2f}|{count or 0}'
                         for sn, fee, billed, refund, count in self.env.cr.fetchall())
        return hashlib.sha256(text.encode()).hexdigest()

    def _itemised_type_sums(self):
        self.ensure_one()
        self.env['omni.shopee.fee.invoice.item'].flush_model()
        self.env.cr.execute("""
            SELECT fee_type, COALESCE(SUM(billed_amount), 0), COALESCE(SUM(refund_amount), 0)
              FROM omni_shopee_fee_invoice_item WHERE invoice_id = %s GROUP BY fee_type
        """, [self.id])
        return {fee: (billed, refund) for fee, billed, refund in self.env.cr.fetchall()}

    def _itemised_problems(self):
        self.ensure_one()
        attachment = self.itemised_attachment_id
        if not attachment or not self.items_digest:
            return [self.env._('Upload the itemised file for invoice %(invoice)s.', invoice=self.name)]
        problems = []
        if hashlib.sha256(attachment.raw.content).hexdigest() != self.itemised_sha256:
            problems.append(self.env._('The itemised file has changed since import. Please reload the itemised file.'))
        if self._items_digest_now() != self.items_digest:
            problems.append(self.env._(
                'Itemised data changed outside the import flow. Please reload the itemised file.'))
        currency = self.currency_id
        sums = self._itemised_type_sums()
        labels = dict(INVOICE_FEE_TYPES)
        lines = {line.fee_type: line for line in self.line_ids if line.fee_type}
        for fee_type in sorted(set(sums) - set(lines)):
            problems.append(self.env._(
                'The itemised file contains %(fee)s, which is absent from the invoice. '
                'Please reload the itemised file.',
                fee=labels[fee_type]))
        for fee_type, line in lines.items():
            billed, refund = sums.get(fee_type, (0.0, 0.0))
            if currency.compare_amounts(billed - refund, line.amount_total):
                problems.append(self.env._(
                    '%(fee)s: itemised %(net)s differs from invoice %(xml)s. Please reload the itemised file.',
                    fee=labels[fee_type], net=currency.format(billed - refund), xml=currency.format(line.amount_total)))
        if self.line_ids.filtered(lambda line: not line.fee_type):
            problems.append(self.env._('Choose a fee type for every invoice line.'))
        return problems

    def _check_itemised(self):
        for invoice in self:
            problems = invoice._itemised_problems()
            if problems:
                raise UserError('\n'.join(problems))

    def _invoice_preflight_problems(self):
        return super()._invoice_preflight_problems() + self._itemised_problems()

    def _itemised_groups(self, data):
        mismatch = []
        if not _same(data['series'], self.series):
            mismatch.append(self.env._('series'))
        if data['number'] != self.number:
            mismatch.append(self.env._('invoice number'))
        if _norm(self.shop_username) and not _same(data['customer_name'], self.shop_username):
            mismatch.append(self.env._('shop username'))
        if mismatch:
            raise UserError(self.env._(
                'The itemised file does not belong to the invoice. Check: %(fields)s.', fields=', '.join(mismatch)))

        types = set(self._fee_types())
        labels = dict(INVOICE_FEE_TYPES)
        foreign = [row for row in data['rows'] if row['fee_type'] not in types]
        if foreign:
            details = [self.env._('row %(row)s (%(fee)s)', row=row['row'], fee=labels[row['fee_type']])
                       for row in foreign[:10]]
            raise UserError(self.env._(
                'The itemised file contains an unlisted fee: %(rows)s.', rows=', '.join(details)))
        groups = defaultdict(lambda: {'billed': 0, 'refund': 0, 'count': 0, 'first': None, 'last': None})
        for row in data['rows']:
            group = groups[(row['order_sn'], row['fee_type'])]
            group['billed'] += max(row['amount'], 0)
            group['refund'] += max(-row['amount'], 0)
            group['count'] += 1
            group['first'] = min(filter(None, (group['first'], row['date'])))
            group['last'] = max(filter(None, (group['last'], row['date'])))
        return groups

    def _validated_itemised_sums(self, data, groups):
        sums = defaultdict(lambda: [0, 0])
        for (_order, fee_type), group in groups.items():
            sums[fee_type][0] += group['billed']
            sums[fee_type][1] += group['refund']
        currency = self.currency_id
        labels = dict(INVOICE_FEE_TYPES)
        problems = []
        for line in self.line_ids:
            billed, refund = sums[line.fee_type]
            if currency.compare_amounts(billed - refund, line.amount_total):
                problems.append(self.env._(
                    '%(fee)s: itemised %(billed)s minus %(refund)s equals %(net)s, invoice %(xml)s.',
                    fee=labels[line.fee_type], billed=currency.format(billed), refund=currency.format(refund),
                    net=currency.format(billed - refund), xml=currency.format(line.amount_total)))
        grand = sum(row['amount'] for row in data['rows'])
        if any(currency.compare_amounts(amount, self.amount_total) for amount in (grand, data['total'])):
            problems.append(self.env._(
                'Itemised rows (%(rows)s), the Total row (%(total)s) and the invoice (%(xml)s) must agree.',
                rows=currency.format(grand), total=currency.format(data['total']),
                xml=currency.format(self.amount_total)))
        if problems:
            raise UserError(self.env._('The itemised file does not match the invoice after VAT.\n%(details)s',
                                       details='\n'.join(problems)))
        return sums

    def _import_itemised(self, content, filename=None):
        self.ensure_one()
        self._check_accountant()
        self.check_access('write')
        if len(content) > MAX_ITEMISED_BYTES:
            raise UserError(self.env._('The itemised file is too large (maximum 20 MB).'))
        if self.state not in ('draft', 'billed'):
            raise UserError(self.env._('Itemised files can only be loaded on draft or billed invoices.'))
        if self.line_ids.filtered(lambda line: not line.fee_type):
            raise UserError(self.env._('Choose a fee type for every invoice line before importing the itemised file.'))
        try:
            data = read_itemised_billing(content)
        except ItemisedError as ex:
            raise UserError(self.env._(ex.args[0])) from None
        groups = self._itemised_groups(data)
        sums = self._validated_itemised_sums(data, groups)
        self._replace_itemised_file(content, filename, groups, sums)
        self.message_post(body=self.env._('Imported %(rows)s rows for %(items)s order and fee pairs.',
                                          rows=len(data['rows']), items=len(groups)))
        return True

    def _replace_itemised_file(self, content, filename, groups, sums):
        # The accounting user, invoice rule, state and spreadsheet totals were checked before these protected writes.
        inv = self._sudo_internal()
        old_attachment = inv.itemised_attachment_id
        inv.item_ids.unlink()
        attachment = self._internal(self.env['ir.attachment']).create({
            'name': filename or f'{self.name}-itemised.xlsx',
            'raw': content, 'res_model': self._name, 'res_id': self.id,
            'company_id': self.company_id.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })
        self._insert_itemised_groups(groups)
        for line in inv.line_ids:
            billed, refund = sums[line.fee_type]
            line.write({'billed_amount': billed, 'refund_amount': refund, 'expected_amount': 0.0, 'variance': 0.0})
        inv.write({
            'itemised_attachment_id': attachment.id, 'itemised_sha256': hashlib.sha256(content).hexdigest(),
            'refund_total': sum(refund for _billed, refund in sums.values()),
            'expected_total': 0.0, 'variance_total': 0.0,
            'items_digest': self._items_digest_now(),
        })
        if old_attachment:
            self._internal(old_attachment).unlink()

    def _insert_itemised_groups(self, groups):
        # The invoice write rule and state were checked before replacing its protected rows.
        # Set stored related company and audit fields directly because SQL bypasses the ORM.
        now = fields.Datetime.now()
        uid = self.env.uid
        company_id = self.company_id.id
        rows = [
            (self.id, company_id, order_sn, fee_type, group['billed'], group['refund'], group['count'],
             group['first'], group['last'], 0, uid, uid, now, now)
            for (order_sn, fee_type), group in sorted(groups.items())
        ]
        if rows:
            execute_values(self.env.cr, """
                INSERT INTO omni_shopee_fee_invoice_item
                    (invoice_id, company_id, order_sn, fee_type, billed_amount, refund_amount, line_count,
                     date_first, date_last, odoo_amount, create_uid, write_uid, create_date, write_date)
                VALUES %s
            """, rows, page_size=ITEM_PAGE_SIZE)
        self.invalidate_recordset(['item_ids', 'item_count'])

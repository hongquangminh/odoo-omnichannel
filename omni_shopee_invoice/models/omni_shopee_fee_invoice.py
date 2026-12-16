# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member
"""Shopee monthly fee invoice."""

import re

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..const import DRAFT_ONLY_FIELDS, INVOICE_STATES, PROTECTED_FIELDS, RESOLUTIONS, SHOPEE_INVOICE_KEY, \
    _INVOICE_GRANT
from .omni_shopee_invoice_locked import internal_granted


def _canonical_vat(value):
    digits = re.sub(r'\D', '', value or '')
    return digits or value


class ShopeeFeeInvoice(models.Model):
    """An imported monthly Shopee fee invoice."""

    _name = 'omni.shopee.fee.invoice'
    _description = 'Shopee Monthly Fee Invoice'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'invoice_date desc, id desc'

    name = fields.Char(compute='_compute_name', store=True)
    store_id = fields.Many2one('omni.store', required=True, index=True, ondelete='restrict',
                               domain=[('channel', '=', 'shopee')])
    store_name = fields.Char(compute='_compute_store_name', store=True, compute_sudo=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='company_id.currency_id')
    form_code = fields.Char(string='Form Code (KHMSHDon)', required=True)
    series = fields.Char(string='Series (KHHDon)', required=True)
    number = fields.Char(string='Invoice Number (SHDon)', required=True)
    invoice_date = fields.Date(string='Invoice Date (NLap)', required=True)
    pbn = fields.Char(string='XML Version')
    seller_vat = fields.Char(string='Seller Tax ID', required=True, index=True)
    seller_name = fields.Char(string='Seller')
    buyer_vat = fields.Char(string='Buyer Tax ID')
    buyer_name = fields.Char(string='Buyer')
    shop_username = fields.Char()
    amount_untaxed = fields.Monetary(string='Untaxed Amount')
    amount_tax = fields.Monetary()
    amount_total = fields.Monetary(string='Invoice Total (G)')
    period_from = fields.Date(
        string='Fee Period Start',
        help='For display and diagnostics. The itemised file determines which fees are settled.')
    period_to = fields.Date(string='Fee Period End')
    accounting_date = fields.Date(string='Bill Accounting Date')
    state = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in INVOICE_STATES],
        required=True, default='draft', tracking=True, index=True)
    line_ids = fields.One2many('omni.shopee.fee.invoice.line', 'invoice_id', string='Invoice Lines')
    bill_id = fields.Many2one('account.move', ondelete='restrict', index=True, copy=False)
    settlement_ids = fields.One2many('omni.shopee.fee.invoice.settlement', 'invoice_id', string='Settlement History')
    expected_total = fields.Monetary(string='Odoo Amount (D)')
    variance_total = fields.Monetary(string='Variance (V = G + R − D)')
    settle_job_uuid = fields.Char(copy=False)
    settle_error = fields.Text(copy=False)
    xml_attachment_id = fields.Many2one('ir.attachment', ondelete='set null', index=True, copy=False)
    pdf_attachment_id = fields.Many2one('ir.attachment', ondelete='set null', index=True, copy=False)
    signing_time = fields.Datetime()
    signer_subject = fields.Char(string='Certificate Subject')
    confirmed_resolution = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in RESOLUTIONS], copy=False)
    confirmed_variance = fields.Monetary(copy=False)
    confirmed_lines_digest = fields.Char(copy=False)
    confirmed_type_variances = fields.Json(copy=False)
    confirmed_reason = fields.Text(copy=False)
    confirmed_ack = fields.Boolean(copy=False)
    bill_problems = fields.Text(copy=False)

    _invoice_key_unique = models.Constraint(
        'unique(seller_vat, form_code, series, number)',
        'This invoice has already been imported.')
    _bill_unique = models.Constraint('unique(bill_id)', 'A bill can belong to only one Shopee fee invoice.')

    @api.depends('form_code', 'series', 'number')
    def _compute_name(self):
        for invoice in self:
            invoice.name = f'{invoice.form_code or ""}{invoice.series or ""}-{invoice.number or ""}'

    @api.depends('store_id.name')
    def _compute_store_name(self):
        for invoice in self:
            store = invoice.store_id
            invoice.store_name = f'{store.name} (#{store.id})' if store else False

    def _sudo_internal(self):
        return self._internal(self)

    def _internal(self, records):
        # Accounting actions call this for technical writes only after verifying the user and target records.
        return records.sudo().with_context(**{SHOPEE_INVOICE_KEY: _INVOICE_GRANT})

    def _check_accountant(self):
        if not (self.env.user.has_group('account.group_account_user')
                or self.env.user.has_group('account.group_account_manager')):
            raise AccessError(self.env._('Only accountants can perform this operation.'))

    def _check_manager(self):
        if not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(self.env._('Only accounting managers can perform this operation.'))

    def _action_open_form(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id,
                'view_mode': 'form', 'target': 'current'}

    def _fee_types(self):
        self.ensure_one()
        return [fee_type for fee_type in self.line_ids.sorted('sequence').mapped('fee_type') if fee_type]

    @api.model_create_multi
    def create(self, vals_list):
        if not internal_granted(self.env):
            raise UserError(self.env._('Use the XML import to create a Shopee fee invoice.'))
        normalized = [
            {**vals, 'seller_vat': _canonical_vat(vals['seller_vat'])} if vals.get('seller_vat') else vals
            for vals in vals_list
        ]
        return super().create(normalized)

    def write(self, vals):
        if not internal_granted(self.env):
            self.check_access('write')
            protected = (PROTECTED_FIELDS | {'company_id', 'currency_id', 'store_name', 'name'}).intersection(vals)
            if protected:
                raise UserError(self.env._(
                    'Use invoice actions to change these fields: %(fields)s.', fields=', '.join(sorted(protected))))
            if DRAFT_ONLY_FIELDS.intersection(vals) and any(invoice.state != 'draft' for invoice in self):
                raise UserError(self.env._('The fee period and store can only be changed on a draft invoice.'))
            if 'store_id' in vals:
                self._check_parties(self._shopee_invoice_store_check(str(vals['store_id'])))
            if 'accounting_date' in vals and any(invoice.state in ('settling', 'settled') for invoice in self):
                raise UserError(self.env._('The accounting date cannot be changed during or after settlement.'))
        if vals.get('seller_vat'):
            vals = {**vals, 'seller_vat': _canonical_vat(vals['seller_vat'])}
        return super().write(vals)

    def action_change_store(self, store_key):
        """Change the store of a draft after validating the selection and invoice parties."""
        self.ensure_one()
        self._check_accountant()
        store = self._shopee_invoice_store_check(store_key)
        return self.write({'store_id': store.id})

    @api.ondelete(at_uninstall=False)
    def _unlink_only_clean_draft(self):
        for invoice in self:
            if invoice.state != 'draft' or invoice.settlement_ids or invoice.bill_id:
                raise UserError(self.env._('Only draft invoices without a bill or settlement history can be deleted.'))

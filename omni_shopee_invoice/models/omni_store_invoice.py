# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Shopee fee invoice accounting settings."""

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools.float_utils import float_compare

from ..const import FEE_TYPE_KEYS, INVOICE_FEE_TYPES

EXPENSE_ACCOUNT_FIELDS = tuple(f'shopee_invoice_account_{fee_type}_id' for fee_type in FEE_TYPE_KEYS)
CHECKED_ACCOUNT_FIELDS = EXPENSE_ACCOUNT_FIELDS + ('shopee_invoice_refund_account_id', 'shopee_adjustment_account_id')
INVOICE_FIELDS = EXPENSE_ACCOUNT_FIELDS + (
    'shopee_invoice_refund_account_id', 'shopee_invoice_journal_id', 'shopee_invoice_misc_journal_id',
    'shopee_invoice_tax_ids',
)


class OmniStoreInvoice(models.Model):
    """Keep fee invoice configuration on the Shopee store."""

    _inherit = 'omni.store'

    shopee_invoice_journal_id = fields.Many2one(
        'account.journal', string='Shopee Fee Bill Journal', domain=[('type', '=', 'purchase')])
    shopee_invoice_misc_journal_id = fields.Many2one(
        'account.journal', string='Shopee Fee Refund and Variance Journal', domain=[('type', '=', 'general')])
    shopee_invoice_account_commission_id = fields.Many2one('account.account', string='Commission Expense Account')
    shopee_invoice_account_service_id = fields.Many2one('account.account', string='Service Fee Expense Account')
    shopee_invoice_account_transaction_id = fields.Many2one('account.account', string='Transaction Fee Expense Account')
    shopee_invoice_account_ams_id = fields.Many2one('account.account', string='AMS Fee Expense Account')
    shopee_invoice_refund_account_id = fields.Many2one(
        'account.account', string='Shopee Fee Refund Account',
        help='Leave empty to use the Shopee adjustment account for fee refunds.')
    shopee_invoice_tax_ids = fields.Many2many(
        'account.tax', 'omni_store_shopee_invoice_tax_rel', string='Input VAT taxes')
    shopee_invoice_tolerance = fields.Float(string='Invoice Rounding Tolerance (VND)', default=10.0)

    @api.constrains('shopee_invoice_tolerance')
    def _check_shopee_invoice_tolerance(self):
        for store in self:
            if not 0.0 <= store.shopee_invoice_tolerance <= 1000.0:
                raise ValidationError(self.env._(
                    'Invoice rounding tolerance must be between 0 and 1,000 VND.'))

    @api.private
    def _shopee_invoice_settings(self):
        """Read invoice settings for accountants who cannot read store records."""
        self.ensure_one()
        store = self.with_context(prefetch_fields=False)
        # Accountants cannot read stores: read only company_id before checking allowed companies.
        company = store.sudo().company_id
        if company not in self.env.companies:
            raise AccessError(self.env._('The store does not belong to an allowed company.'))
        # Read only invoice configuration after the company check and drop elevation from all returned records.
        store = store.sudo()
        refund_account = store.shopee_invoice_refund_account_id.with_env(self.env)
        return {
            'company': company.with_env(self.env),
            'journal': store.shopee_invoice_journal_id.with_env(self.env),
            'misc_journal': store.shopee_invoice_misc_journal_id.with_env(self.env),
            'accounts': {
                fee_type: store[f'shopee_invoice_account_{fee_type}_id'].with_env(self.env)
                for fee_type in FEE_TYPE_KEYS
            },
            'refund_account': refund_account or self._shopee_payment_settings()['adjustment_account'],
            'taxes': store.shopee_invoice_tax_ids.with_env(self.env),
            'tolerance': store.shopee_invoice_tolerance,
        }

    def _shopee_invoice_tax_for(self, rate):
        return self._shopee_invoice_settings()['taxes'].filtered(
            lambda tax: float_compare(tax.amount, rate, precision_digits=4) == 0)

    def _shopee_invoice_account(self, fee_type):
        return self._shopee_invoice_settings()['accounts'][fee_type]

    def _shopee_invoice_refund_account(self):
        return self._shopee_invoice_settings()['refund_account']

    def _shopee_invoice_isolated_accounts(self):
        """Keep fee invoice entries off accounts used to reconcile the wallet."""
        journal = self._shopee_payment_settings()['wallet_journal']
        method_lines = journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids
        return journal.default_account_id | method_lines.payment_account_id

    def _shopee_invoice_tax_problems(self, taxes, company):
        problems = []
        rates = []
        for tax in taxes:
            if (tax.type_tax_use != 'purchase' or tax.amount_type != 'percent' or tax.price_include
                    or tax.company_id != company):
                problems.append(self.env._(
                    'Tax %(tax)s must be a price-excluded purchase percentage tax for the store company.',
                    tax=tax.display_name))
            if any(float_compare(tax.amount, rate, precision_digits=4) == 0 for rate in rates):
                problems.append(self.env._(
                    'Tax %(tax)s duplicates another configured input VAT rate.', tax=tax.display_name))
            rates.append(tax.amount)
        return problems

    @api.constrains(*INVOICE_FIELDS, 'shopee_adjustment_account_id', 'shopee_fee_clearing_account_id',
                    'shopee_wallet_journal_id', 'company_id')
    def _check_shopee_invoice_config(self):
        for store in self:
            if not any(store[field] for field in INVOICE_FIELDS):
                continue
            company = store.company_id
            isolated = store._shopee_invoice_isolated_accounts()
            clearing = store.shopee_fee_clearing_account_id
            for field in CHECKED_ACCOUNT_FIELDS:
                account = store[field]
                if not account:
                    continue
                # QA Task 1: the label must translate from its defining module (some of these fields belong to
                # omni_shopee_payment, whose catalog omni_shopee_invoice does not carry).
                label = store._fields[field]._description_string(self.env)
                if company not in account.company_ids:
                    raise ValidationError(self.env._(
                        'Account %(acc)s does not belong to company %(company)s.',
                        acc=account.display_name, company=company.name))
                if not (account.account_type or '').startswith(('expense', 'income')):
                    raise ValidationError(self.env._(
                        '%(label)s must be an expense or income account (%(acc)s).',
                        label=label, acc=account.display_name))
                if account == clearing or account in isolated:
                    raise ValidationError(self.env._(
                        '%(label)s cannot use the provisional payable or Shopee wallet accounts (%(acc)s).',
                        label=label, acc=account.display_name))
            tax_problems = store._shopee_invoice_tax_problems(store.shopee_invoice_tax_ids, company)
            if tax_problems:
                raise ValidationError('\n'.join(tax_problems))
            journal = store.shopee_invoice_journal_id
            if journal and (journal.type != 'purchase' or journal.company_id != company):
                raise ValidationError(self.env._(
                    'The fee bill journal must be a purchase journal for company %(company)s.', company=company.name))
            journal = store.shopee_invoice_misc_journal_id
            if journal and (journal.type != 'general' or journal.company_id != company):
                raise ValidationError(self.env._(
                    'The fee refund and variance journal must be a miscellaneous journal for company %(company)s.',
                    company=company.name))

    def _shopee_invoice_config_missing(self, fee_types=()):
        settings = self._shopee_invoice_settings()
        payment = self._shopee_payment_settings()
        required = [
            (settings['journal'], self.env._('Shopee Fee Bill Journal')),
            (settings['misc_journal'], self.env._('Shopee Fee Refund and Variance Journal')),
            (settings['taxes'], self.env._('Input VAT taxes')),
            (payment['vendor_partner'], self.env._('Shopee Partner')),
            (payment['fee_clearing_account'], self.env._('Shopee Provisional Payable Account')),
            (payment['adjustment_account'], self.env._('Shopee Adjustment Account')),
        ]
        labels = dict(INVOICE_FEE_TYPES)
        required.extend(
            (settings['accounts'][fee_type],
             self.env._('Expense account for %(fee)s', fee=self.env._(labels[fee_type])))
            for fee_type in fee_types
        )
        return [label for value, label in required if not value]

    def _shopee_invoice_currency_name(self):
        return self._shopee_invoice_settings()['company'].currency_id.name

    def _shopee_invoice_preflight_problems(self, fee_types=()):
        settings = self._shopee_invoice_settings()
        payment = self._shopee_payment_settings()
        company = settings['company']
        problems = []
        missing = self._shopee_invoice_config_missing(fee_types)
        if missing:
            problems.append(self.env._('Missing configuration: %(fields)s.', fields=', '.join(missing)))
        if self._shopee_invoice_currency_name() != 'VND':
            problems.append(self.env._('Company %(company)s must use VND.', company=company.name))
        clearing = payment['fee_clearing_account']
        if clearing:
            if not clearing.active:
                problems.append(self.env._(
                    'Provisional payable account %(acc)s is no longer active.', acc=clearing.display_name))
            if not clearing.reconcile:
                problems.append(self.env._(
                    'Provisional payable account %(acc)s must allow reconciliation (reconcile).',
                    acc=clearing.display_name))
            if clearing.account_type != 'liability_payable':
                problems.append(self.env._(
                    'Provisional payable account %(acc)s must have type liability_payable.', acc=clearing.display_name))
            if company not in clearing.company_ids:
                problems.append(self.env._(
                    'Provisional payable account %(acc)s does not belong to company %(company)s.',
                    acc=clearing.display_name, company=company.name))
        vendor = payment['vendor_partner'].commercial_partner_id
        if vendor and not (vendor.vat or '').strip():
            problems.append(self.env._('Enter a tax ID for Shopee partner %(partner)s.', partner=vendor.display_name))
        if company.tax_calculation_rounding_method != 'round_per_line':
            problems.append(self.env._(
                'Company %(company)s must round tax per line (round_per_line) to match the invoice. '
                'Changing the rounding method affects all accounting documents.',
                company=company.name))
        problems.extend(self._shopee_invoice_tax_problems(settings['taxes'], company))
        return problems

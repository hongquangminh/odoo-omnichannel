# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Select a Shopee store and import a fee invoice from XML."""

import calendar
import re
from datetime import date

# pylint: disable-next=no-name-in-module
from psycopg2.errors import UniqueViolation

from odoo import api, models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command

from ..xml_parser import InvoiceXmlError, parse_fee_invoice_xml


def _digits(value):
    return re.sub(r'\D', '', value or '')


class ShopeeFeeInvoiceImport(models.Model):
    """Find an authorized store and import a draft invoice."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    @api.model
    def _available_invoice_stores(self, extra_domain):
        self._check_accountant()
        company_ids = self.env.companies.ids
        # Accountants cannot read stores. Restrict elevated lookup to Shopee stores in active allowed companies.
        return self.env['omni.store'].sudo().with_context(prefetch_fields=False).search([
            ('channel', '=', 'shopee'), ('company_id', 'in', company_ids), *extra_domain,
        ], order='name, id')

    @api.model
    @api.private
    def _shopee_invoice_store_choices(self):
        return [(str(store.id), f'{store.name} (#{store.id})') for store in self._available_invoice_stores([])]

    @api.model
    @api.private
    def _shopee_invoice_store_by_shop_id(self, shop_id):
        self._check_accountant()
        if not shop_id:
            return []
        return self._available_invoice_stores([('shopee_shop_id', '=', shop_id)]).ids

    @api.model
    @api.private
    def _shopee_invoice_store_check(self, store_key):
        try:
            store_id = int(store_key)
        except (ValueError, TypeError):
            store_id = 0
        store = self._available_invoice_stores([('id', '=', store_id)])
        if not store:
            raise AccessError(self.env._('The selected Shopee store was not found.'))
        return store.with_env(self.env)

    @api.model
    def _import_check_parties(self, data, store):
        vendor = store._shopee_payment_settings()['vendor_partner'].commercial_partner_id
        if not vendor:
            raise UserError(self.env._('Configure a Shopee partner for the store.'))
        if not _digits(vendor.vat):
            raise UserError(self.env._('Enter tax ID %(vat)s on the Shopee partner before importing.',
                                       vat=data['seller_vat']))
        if _digits(vendor.vat) != _digits(data['seller_vat']):
            raise UserError(self.env._('Seller tax ID on the invoice does not match the Shopee partner.'))
        company = store._shopee_invoice_settings()['company']
        if not _digits(company.partner_id.vat):
            raise UserError(self.env._('Set a tax ID for the store company before importing.'))
        if _digits(company.partner_id.vat) != _digits(data['buyer_vat']):
            raise UserError(self.env._('Buyer tax ID on the invoice does not match the store company.'))

    def _check_parties(self, store=None):
        for invoice in self:
            invoice._import_check_parties(
                {'seller_vat': invoice.seller_vat, 'buyer_vat': invoice.buyer_vat}, store or invoice.store_id)

    def _invoice_preflight_problems(self):
        self.ensure_one()
        problems = self.store_id._shopee_invoice_preflight_problems(self._fee_types())
        try:
            self._check_parties()
        except AccessError:
            raise
        except UserError as ex:
            problems.append(ex.args[0])
        return problems

    def _invoice_preflight(self):
        for invoice in self:
            problems = invoice._invoice_preflight_problems()
            if problems:
                raise UserError('\n'.join(problems))

    @api.model
    def _import_xml(self, xml_bytes, xml_name=None, pdf_bytes=None, pdf_name=None, store_key=None):
        """Import an XML invoice and its optional PDF as an accounting user."""
        self._check_accountant()
        try:
            data = parse_fee_invoice_xml(xml_bytes)
        except InvoiceXmlError as ex:
            raise UserError(self.env._(ex.args[0])) from None

        shop_id = data['shop_id']
        store_ids = self._shopee_invoice_store_by_shop_id(shop_id)
        if store_key:
            store = self._shopee_invoice_store_check(store_key)
        elif len(store_ids) == 1:
            store = self.env['omni.store'].browse(store_ids[0])
        else:
            raise UserError(self.env._('The Shopee store could not be identified. Please choose a store manually.'))
        self._import_check_parties(data, store)
        self._check_import_duplicate(data)
        try:
            with self.env.cr.savepoint():
                invoice = self._create_imported_invoice(data, store)
                self._attach_import_files(invoice, xml_bytes, xml_name, pdf_bytes, pdf_name)
                invoice.message_post(body=self.env._('Imported the fee invoice from XML.'))
                if store_key and shop_id and store.id not in store_ids:
                    invoice.message_post(body=self.env._(
                        'The store was selected manually and does not match the shop ID in the XML.'))
        except UniqueViolation as ex:
            if ex.diag.constraint_name != f'{self._table}_invoice_key_unique':
                raise
            raise UserError(self.env._('This invoice has already been imported.')) from None
        return self.browse(invoice.id)

    @api.model
    def _check_import_duplicate(self, data):
        seller_vat = _digits(data['seller_vat']) or data['seller_vat']
        key = [
            ('seller_vat', '=', seller_vat),
            ('form_code', '=', data['form_code']),
            ('series', '=', data['series']),
            ('number', '=', data['number']),
        ]
        # sudo: check global invoice uniqueness across companies after verifying user, company and parties.
        existing = self.sudo().search(key, limit=1)
        if not existing:
            return
        visible = self.search([('id', '=', existing.id)], limit=1)
        if visible:
            raise UserError(self.env._('Invoice %(invoice)s has already been imported.', invoice=visible.name))
        raise UserError(self.env._('This invoice has already been imported.'))

    @api.model
    def _create_imported_invoice(self, data, store):
        period_from = period_to = False
        if data['period']:
            year, month = data['period']
            period_from = date(year, month, 1)
            period_to = date(year, month, calendar.monthrange(year, month)[1])
        fields_to_copy = ('form_code', 'series', 'number', 'invoice_date', 'pbn', 'seller_vat', 'seller_name',
                          'buyer_vat', 'buyer_name', 'shop_username', 'amount_untaxed', 'amount_tax', 'amount_total',
                          'signing_time', 'signer_subject')
        # The accounting user, company, parties and key have been checked before creating protected XML fields.
        return self._sudo_internal().create({
            **{field: data[field] for field in fields_to_copy},
            'store_id': store.id, 'accounting_date': data['invoice_date'],
            'period_from': period_from, 'period_to': period_to,
            'line_ids': [Command.create(line) for line in data['lines']],
        })

    @api.model
    def _attach_import_files(self, invoice, xml_bytes, xml_name, pdf_bytes, pdf_name):
        # These immutable attachments belong to the invoice just created after the accounting and company checks.
        attachments = self._internal(self.env['ir.attachment'])
        target = {
            'res_model': self._name, 'res_id': invoice.id, 'company_id': invoice.company_id.id,
            'res_field': False, 'type': 'binary', 'url': False, 'public': False, 'access_token': False,
        }
        values = {'xml_attachment_id': attachments.create(dict(
            target, name=xml_name or f'{invoice.name}.xml', raw=xml_bytes, mimetype='application/xml')).id}
        if pdf_bytes:
            values['pdf_attachment_id'] = attachments.create(dict(
                target, name=pdf_name or f'{invoice.name}.pdf', raw=pdf_bytes, mimetype='application/pdf')).id
        invoice.write(values)

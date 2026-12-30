# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Escrow foundation ported from XEDAP P/ at 7c945c2."""
from datetime import datetime

import logging

import psycopg2
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError, raise_transient_error

from ..escrow_normalizer import normalize_escrow
from ..const import FEE_TYPES
from .sale_order import BUSINESS_ERRORS


_logger = logging.getLogger(__name__)

REOPEN_BUSY_ERRORS = BUSINESS_ERRORS + (
    psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure, psycopg2.errors.DeadlockDetected,
)


class EscrowListingIncomplete(Exception):
    """Shopee still reports more pages in the smallest discovery window."""


FEE_ACCOUNT_FIELDS = (
    'shopee_fee_clearing_account_id', 'shopee_fee_account_commission_id', 'shopee_fee_account_service_id',
    'shopee_fee_account_transaction_id', 'shopee_fee_account_ams_id', 'shopee_fee_account_shipping_id',
    'shopee_fee_account_return_shipping_id', 'shopee_fee_account_other_id', 'shopee_adjustment_account_id',
)


class OmniStorePayment(models.Model):
    """Accounting settings separated from marketplace credentials and operations."""

    _inherit = 'omni.store'
    shopee_escrow_sync_enabled = fields.Boolean(string='Sync Escrow')
    shopee_escrow_start_date = fields.Date(string='Sync Escrow From')
    shopee_escrow_sync_state_ids = fields.One2many('omni.shopee.escrow.sync.state', 'store_id')
    shopee_wallet_journal_id = fields.Many2one('account.journal',
                                               domain=[('type', '=', 'bank')])

    shopee_vendor_partner_id = fields.Many2one('res.partner', string='Shopee Partner (Vendor)')
    shopee_fee_clearing_account_id = fields.Many2one('account.account', string='Shopee Provisional Payable Account')
    shopee_fee_account_commission_id = fields.Many2one('account.account', string='Fixed Fee Account')
    shopee_fee_account_service_id = fields.Many2one('account.account', string='Service Fee Account')
    shopee_fee_account_transaction_id = fields.Many2one('account.account', string='Transaction Fee Account')
    shopee_fee_account_ams_id = fields.Many2one('account.account', string='AMS Fee Account')
    shopee_fee_account_shipping_id = fields.Many2one('account.account', string='Shipping Fee Account')
    shopee_fee_account_return_shipping_id = fields.Many2one('account.account', string='Return Shipping Fee Account')
    shopee_fee_account_other_id = fields.Many2one('account.account', string='Other Fees Account')
    shopee_adjustment_account_id = fields.Many2one('account.account')
    shopee_payment_tolerance = fields.Float(string='Allowed Difference', default=1.0)
    shopee_escrow_wait_days = fields.Integer(string='Days to Wait for Invoice / Credit Note', default=7)
    shopee_auto_credit_note = fields.Boolean(string='Automatically Create Return Credit Notes', default=True)
    shopee_return_allowance_account_id = fields.Many2one(
        'account.account', string='Sales Allowance Account (Customer Keeps Goods)',
        domain=[('account_type', 'in', ('income', 'income_other'))],
        help=('Income line on a return credit note with no goods returned (refund only, or Shopee cancelled / has '
              "not collected the return), e.g. 5213. Leave empty to keep the product's income account."))

    shopee_return_goods_account_id = fields.Many2one(
        'account.account', string='Sales Returns Account',
        domain=[('account_type', 'in', ('income', 'income_other'))],
        help=('Income line on a return credit note with goods received back into stock, e.g. 5212. Different from '
              "the sales allowance account. Leave empty to keep the product's income account."))

    def _shopee_wallet_method_lines(self):
        journal = self.shopee_wallet_journal_id
        return journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids

    @api.constrains('shopee_wallet_journal_id', 'shopee_vendor_partner_id', 'company_id',
                    'shopee_return_allowance_account_id', 'shopee_return_goods_account_id', *FEE_ACCOUNT_FIELDS)
    def _check_shopee_payment_config(self):
        for integration in self:
            company = integration.company_id
            journal = integration.shopee_wallet_journal_id
            if journal:
                lines = integration._shopee_wallet_method_lines()
                if not lines or lines.filtered(lambda line: not line.payment_account_id):
                    raise ValidationError(self.env._(
                        'Journal "%s": all inbound/outbound payment methods must have an outstanding account, '
                        'otherwise payments will not generate fee entries.', journal.display_name))
                if company and journal.company_id != company:
                    raise ValidationError(self.env._(
                        'The Shopee wallet journal must belong to company %s.', company.name))
            for field in FEE_ACCOUNT_FIELDS:
                account = integration[field]
                if account and company and company not in account.company_ids:
                    raise ValidationError(self.env._(
                        'Account %(acc)s does not belong to company %(co)s.',
                        acc=account.display_name, co=company.name))
            partner = integration.shopee_vendor_partner_id
            if partner.company_id and company and partner.company_id != company:
                raise ValidationError(self.env._(
                    'The Shopee partner must be shared or belong to company %s.', company.name))
            for field in ('shopee_return_allowance_account_id', 'shopee_return_goods_account_id'):
                account = integration[field]
                if account and (account.account_type not in ('income', 'income_other')
                                or (company and company not in account.company_ids)):
                    raise ValidationError(self.env._(
                        '%(label)s %(acc)s must be an income account of company %(co)s.',
                        label=integration._fields[field].string, acc=account.display_name, co=company.name))
            allowance = integration.shopee_return_allowance_account_id
            if allowance and allowance == integration.shopee_return_goods_account_id:
                raise ValidationError(self.env._(
                    'The sales allowance and sales returns accounts must be different (%s).', allowance.display_name))

    def _shopee_escrow_sync_state(self):
        self.ensure_one()
        self._shopee_payment_settings()
        # sudo: discovery cursor is internal state; company was checked above, users never write it.
        state_model = self.env['omni.shopee.escrow.sync.state'].sudo()
        state = state_model.search([('store_id', '=', self.id)], limit=1)
        if not state:
            try:
                with self.env.cr.savepoint():
                    state = state_model.create({'store_id': self.id})
            except psycopg2.errors.UniqueViolation:
                raise_transient_error(
                    self.env, self.env._('The escrow sync state is being created in another transaction.'), seconds=30)
        return state

    @api.private
    def _shopee_payment_settings(self):
        """Read accounting configuration without granting access to store operations or secrets."""
        self.ensure_one()
        # Accountants cannot read stores: only company_id may be read before the company check.
        company = self.sudo().with_context(prefetch_fields=False).company_id
        if company not in self.env.companies:
            raise AccessError(self.env._('The store does not belong to an allowed company.'))
        # Read only accounting configuration after the company check; never return an elevated recordset.
        store = self.sudo().with_context(prefetch_fields=False)
        return {
            'escrow_start_date': store.shopee_escrow_start_date,
            'wallet_journal': store.shopee_wallet_journal_id.with_env(self.env),
            'vendor_partner': store.shopee_vendor_partner_id.with_env(self.env),
            'fee_clearing_account': store.shopee_fee_clearing_account_id.with_env(self.env),
            'fee_accounts': {
                fee_type: store[f'shopee_fee_account_{fee_type}_id'].with_env(self.env)
                for fee_type, _label in FEE_TYPES if fee_type != 'adjustment'
            },
            'adjustment_account': store.shopee_adjustment_account_id.with_env(self.env),
            'payment_tolerance': store.shopee_payment_tolerance,
            'escrow_wait_days': store.shopee_escrow_wait_days,
            'auto_credit_note': store.shopee_auto_credit_note,
            'return_allowance_account': store.shopee_return_allowance_account_id.with_env(self.env),
            'return_goods_account': store.shopee_return_goods_account_id.with_env(self.env),
            'shop_tz': store.shop_tz,
        }

    def _shopee_fee_account(self, fee_type):
        """Resolve a configured fee account, falling back to the clearing account."""
        settings = self._shopee_payment_settings()
        if fee_type == 'adjustment':
            return settings['adjustment_account']
        return settings['fee_accounts'][fee_type] or settings['fee_clearing_account']

    def _shopee_local_date(self, dt_utc):
        """Calendar day in the shop timezone, independent of the accountant's timezone."""
        settings = self._shopee_payment_settings()
        return fields.Date.context_today(self.with_context(tz=settings['shop_tz']), dt_utc)

    def _shopee_day_start_utc(self, day):
        """Convert the shop's local midnight to naive UTC."""
        settings = self._shopee_payment_settings()
        local = pytz.timezone(settings['shop_tz']).localize(datetime.combine(day, datetime.min.time()))
        return local.astimezone(pytz.utc).replace(tzinfo=None)

    def _shopee_payment_config_missing(self):
        """List missing mandatory accounting settings without reading the store directly."""
        settings = self._shopee_payment_settings()
        required = {
            'escrow_start_date': self.env._('Start Date'),
            'wallet_journal': self.env._('Shopee Wallet Journal'),
            'vendor_partner': self.env._('Shopee Partner'),
            'fee_clearing_account': self.env._('Shopee Provisional Payable Account'),
            'adjustment_account': self.env._('Shopee Adjustment Account'),
        }
        return [label for key, label in required.items() if not settings[key]]

    @api.constrains('orders_cut_off_datetime', 'shop_tz', 'shopee_escrow_start_date', 'channel')
    def _check_shopee_escrow_cutover_start(self):
        self._shopee_check_cutover_start('shopee_escrow_start_date')

    def _shopee_escrow_cutover_reasons(self, order_sns):
        """Batch-classify releases whose sales orders have not yet been mapped locally."""
        if self.channel != 'shopee' or not self.orders_cut_off_datetime or not order_sns:
            return {}
        rows = self._shopee_lookup_skipped_rows(order_sns)
        legacy = {sn for sn, row in rows.items() if row.state == 'cutover_legacy'}
        mapping = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.id), ('res_model', '=', 'sale.order'), ('code', 'in', order_sns),
        ])
        existing_ids = set(self.env['sale.order'].browse(mapping.mapped('res_id')).exists().ids)
        mapped = {entry.code for entry in mapping if entry.res_id in existing_ids}
        unresolved = sorted(set(order_sns) - legacy - mapped)
        details = self.adapter._fetch_order_details(unresolved) if unresolved else []
        by_sn = {detail['order_sn']: detail for detail in details}
        return {sn: self._shopee_cutover_gate(by_sn.get(sn, {}), sn, rows=rows, allow_manual=False)
                for sn in sorted(legacy.union(unresolved))}

    def _shopee_allow_escrow_sync(self, order_sn):
        try:
            reason = self._shopee_escrow_cutover_reasons([order_sn]).get(order_sn)
        except ShopeeAPIError as ex:
            self._omni_reraise_if_transient(ex)
            raise
        except ShopeeResponseFormatError:
            reason = 'unknown_create_time'
        if reason == 'unknown_create_time':
            raise_transient_error(
                self.env, self.env._('The creation time of Shopee order %s could not be verified.', order_sn),
                seconds=300)
        return not reason

    def _shopee_sync_escrow(self, order_sn, release_time=None):
        """Job: refresh one escrow from Shopee and try to settle it (spec §4.4)."""
        self.ensure_one()
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        if not self._shopee_allow_escrow_sync(order_sn):
            return None
        escrow_model = self.env['omni.shopee.escrow']
        escrow = escrow_model.search([('store_id', '=', self.id), ('order_sn', '=', order_sn)], limit=1)
        if escrow and escrow.state == 'skipped' and escrow.skip_reason == 'manual':
            escrow._return_orders().with_env(self.env)._shopee_credit_note_safely()
            return escrow
        if escrow and escrow.state == 'posted' and not escrow._uncredited_return_orders():
            escrow._check_post_release_return()
            return escrow
        try:
            detail = self.adapter.get_escrow_detail_full(order_sn)
        except ShopeeAPIError as ex:
            self._omni_reraise_if_transient(ex)
            # A discovered release already has a durable job. Surface the failure there.
            if release_time:
                raise ShopeeResponseFormatError('get_escrow_detail', 'released_escrow') from None
            _logger.info('Shopee escrow unavailable [%s]', ex.base_code)
            return None
        if not isinstance(detail, dict) or detail.get('order_sn') != str(order_sn):
            raise ShopeeResponseFormatError('get_escrow_detail', 'order_sn')
        if escrow:
            # The API call may outlast a backlog settlement; re-read under its posting lock.
            escrow._lock_row()
        if escrow and escrow.state == 'posted':
            normalize_escrow(detail)
            escrow._refresh_refund_evidence(detail)
            escrow._uncredited_return_orders().with_env(self.env)._shopee_credit_note_safely()
            escrow._check_post_release_return()
            return escrow
        # Roll back partial changes even if an inline caller catches the validation error.
        with self.env.cr.savepoint():
            order = self.env['sale.order']._omni_from_external(self, order_sn, raise_error=False)
            if not escrow:
                try:
                    with self.env.cr.savepoint():
                        escrow = escrow_model._with_synced_write().create({
                            'store_id': self.id, 'order_sn': order_sn, 'order_id': order.id,
                        }).with_env(self.env)  # the grant ends with the creation
                except psycopg2.errors.UniqueViolation:
                    raise_transient_error(
                        self.env, self.env._('Escrow %s is being created in another transaction.', order_sn),
                        seconds=30,
                    )
            elif order and not escrow.order_id:
                escrow._write_synced({'order_id': order.id})
            if not escrow.currency_id:
                escrow._write_synced({'currency_id': self._shopee_order_currency(order_sn).id})
            escrow._apply_escrow_detail(detail, release_time=release_time)
        escrow._sync_state_after_apply()
        escrow._try_post()
        # The escrow is where a refund shows up (Shopee's return status does not move): credit notes of its
        # returns are created now; each posting re-evaluates the escrow (trigger e). After _try_post, so a
        # refund taken back after the release meets an escrow already settled for what was paid (§5.3).
        escrow._return_orders().with_env(self.env)._shopee_credit_note_safely()
        return escrow

    def _shopee_order_currency(self, order_sn):
        """Shopee currency of the order, from Shopee itself (spec U1); empty when unknown."""
        try:
            detail = self.adapter.get_order_detail(order_sn) or {}
        except ShopeeAPIError as ex:
            self._omni_reraise_if_transient(ex)
            _logger.info('Shopee currency unavailable [%s]', ex.base_code)
            return self.env['res.currency']
        code = (detail.get('currency') or '').strip()
        return self.env['res.currency'].search([('name', '=', code)], limit=1) if code else self.env['res.currency']

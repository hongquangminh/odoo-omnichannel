# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Escrow foundation ported from XEDAP P/ at 7c945c2."""
from datetime import datetime

import psycopg2
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.omni_shopee.exceptions import raise_transient_error

from ..const import FEE_TYPES


FEE_ACCOUNT_FIELDS = (
    'shopee_fee_clearing_account_id', 'shopee_fee_account_commission_id', 'shopee_fee_account_service_id',
    'shopee_fee_account_transaction_id', 'shopee_fee_account_ams_id', 'shopee_fee_account_shipping_id',
    'shopee_fee_account_return_shipping_id', 'shopee_fee_account_other_id', 'shopee_adjustment_account_id',
)


class OmniStorePayment(models.Model):
    """Accounting settings separated from marketplace credentials and operations."""

    _inherit = 'omni.store'
    shopee_escrow_sync_enabled = fields.Boolean(string='Đồng bộ escrow')
    shopee_escrow_start_date = fields.Date(string='Bắt đầu đồng bộ escrow từ')
    shopee_escrow_sync_state_ids = fields.One2many('omni.shopee.escrow.sync.state', 'store_id')
    shopee_wallet_journal_id = fields.Many2one('account.journal', string='Journal ví Shopee',
                                               domain=[('type', '=', 'bank')])

    shopee_vendor_partner_id = fields.Many2one('res.partner', string='Đối tác Shopee (nhà cung cấp)')
    shopee_fee_clearing_account_id = fields.Many2one('account.account', string='TK phải trả Shopee tạm tính')
    shopee_fee_account_commission_id = fields.Many2one('account.account', string='TK phí cố định')
    shopee_fee_account_service_id = fields.Many2one('account.account', string='TK phí dịch vụ')
    shopee_fee_account_transaction_id = fields.Many2one('account.account', string='TK phí thanh toán')
    shopee_fee_account_ams_id = fields.Many2one('account.account', string='TK phí AMS')
    shopee_fee_account_shipping_id = fields.Many2one('account.account', string='TK phí vận chuyển')
    shopee_fee_account_return_shipping_id = fields.Many2one('account.account', string='TK phí ship hoàn')
    shopee_fee_account_other_id = fields.Many2one('account.account', string='TK phí khác')
    shopee_adjustment_account_id = fields.Many2one('account.account', string='TK điều chỉnh Shopee')
    shopee_payment_tolerance = fields.Float(string='Ngưỡng lệch cho phép', default=1.0)
    shopee_escrow_wait_days = fields.Integer(string='Số ngày chờ hoá đơn / credit note', default=7)
    shopee_auto_credit_note = fields.Boolean(string='Tự tạo credit note đơn hoàn', default=True)
    shopee_return_allowance_account_id = fields.Many2one(
        'account.account', string='TK giảm giá hàng bán (khách giữ hàng)',
        domain=[('account_type', 'in', ('income', 'income_other'))],
        help='Dòng doanh thu của credit note đơn hoàn không có hàng về (chỉ hoàn tiền, hoặc Shopee huỷ / chưa lấy '
             'hàng hoàn), ví dụ 5213. Để trống: giữ TK doanh thu của sản phẩm.')

    shopee_return_goods_account_id = fields.Many2one(
        'account.account', string='TK hàng bán bị trả lại',
        domain=[('account_type', 'in', ('income', 'income_other'))],
        help='Dòng doanh thu của credit note đơn hoàn có hàng về kho, ví dụ 5212. Khác TK giảm giá hàng bán. '
             'Để trống: giữ TK doanh thu của sản phẩm.')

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
                        'Journal "%s": mọi phương thức thanh toán vào/ra phải có tài khoản outstanding, '
                        'nếu không payment sẽ không sinh bút toán phí.', journal.display_name))
                if company and journal.company_id != company:
                    raise ValidationError(self.env._('Journal ví Shopee phải thuộc công ty %s.', company.name))
            for field in FEE_ACCOUNT_FIELDS:
                account = integration[field]
                if account and company and company not in account.company_ids:
                    raise ValidationError(self.env._(
                        'Tài khoản %(acc)s không thuộc công ty %(co)s.', acc=account.display_name, co=company.name))
            partner = integration.shopee_vendor_partner_id
            if partner.company_id and company and partner.company_id != company:
                raise ValidationError(self.env._('Đối tác Shopee phải dùng chung hoặc thuộc công ty %s.', company.name))
            for field in ('shopee_return_allowance_account_id', 'shopee_return_goods_account_id'):
                account = integration[field]
                if account and (account.account_type not in ('income', 'income_other')
                                or (company and company not in account.company_ids)):
                    raise ValidationError(self.env._(
                        '%(label)s %(acc)s phải là tài khoản doanh thu của công ty %(co)s.',
                        label=integration._fields[field].string, acc=account.display_name, co=company.name))
            allowance = integration.shopee_return_allowance_account_id
            if allowance and allowance == integration.shopee_return_goods_account_id:
                raise ValidationError(self.env._(
                    'TK giảm giá hàng bán và TK hàng bán bị trả lại phải khác nhau (%s).', allowance.display_name))

    def _shopee_escrow_sync_state(self):
        self.ensure_one()
        self._shopee_payment_settings()
        # Discovery cursor is separate from the store row; company was checked above.
        state_model = self.env['omni.shopee.escrow.sync.state'].sudo()
        state = state_model.search([('store_id', '=', self.id)], limit=1)
        if not state:
            try:
                with self.env.cr.savepoint():
                    state = state_model.create({'store_id': self.id})
            except psycopg2.errors.UniqueViolation:
                raise_transient_error(
                    self.env, self.env._('Trạng thái escrow đang được tạo ở giao dịch khác.'), seconds=30)
        return state

    @api.private
    def _shopee_payment_settings(self):
        """Read accounting configuration without granting access to store operations or secrets."""
        self.ensure_one()
        # Accountants cannot read stores: only company_id may be read before the company check.
        company = self.sudo().with_context(prefetch_fields=False).company_id
        if company not in self.env.companies:
            raise AccessError(self.env._('Cửa hàng không thuộc công ty được phép.'))
        # Read only accounting configuration after the company check; never return an elevated recordset.
        store = self.sudo().with_context(prefetch_fields=False)
        return {
            'escrow_sync_enabled': store.shopee_escrow_sync_enabled,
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
            'escrow_start_date': self.env._('Ngày bắt đầu'),
            'wallet_journal': self.env._('Journal ví Shopee'),
            'vendor_partner': self.env._('Đối tác Shopee'),
            'fee_clearing_account': self.env._('TK phải trả Shopee tạm tính'),
            'adjustment_account': self.env._('TK điều chỉnh Shopee'),
        }
        return [label for key, label in required.items() if not settings[key]]

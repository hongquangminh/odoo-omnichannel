# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member,duplicate-code
"""Shopee channel extension on omni.store."""

from contextlib import contextmanager
from markupsafe import Markup

from odoo import api, fields, models
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from .. import const
from ..exceptions import is_transient_error
from ..shopee_api import ShopeeAPIClient


class OmniStore(models.Model):
    """Extend omni.store with Shopee channel settings, tokens, and adapter configuration."""

    _inherit = 'omni.store'

    channel = fields.Selection(
        selection_add=[('shopee', 'Shopee')],
        ondelete={'shopee': 'set default'},
    )
    shopee_partner_id = fields.Char(
        groups='omni_core.group_omni_manager',
    )
    shopee_partner_key = fields.Char(
        groups='omni_core.group_omni_manager',
    )
    shopee_push_partner_key = fields.Char(
        groups='omni_core.group_omni_manager',
    )
    shopee_shop_id = fields.Char(
        index=True,
    )
    shopee_shop_name = fields.Char()
    shopee_endpoint = fields.Selection(
        selection=[
            ('production_singapore', 'Production Singapore'),
            ('production_china', 'Production China'),
            ('production_brazil', 'Production Brazil'),
            ('test', 'Test'),
            ('test_china', 'Test China'),
        ],
        default='production_singapore',
        string='Shopee API Endpoint',
    )

    _shopee_shop_id_uniq = models.Constraint(
        'UNIQUE (shopee_shop_id)',
        'Shopee Shop ID must be unique across the entire database.',
    )

    @property
    def adapter(self):
        """Adapter instance property for test convenience."""
        return self._omni_get_adapter()

    @api.model_create_multi
    def create(self, vals_list):
        stores = super().create(vals_list)
        for store in stores:
            if store.channel == 'shopee':
                store._shopee_ensure_token()
        return stores

    def write(self, vals):
        res = super().write(vals)
        if vals.get('channel') == 'shopee':
            for store in self:
                store._shopee_ensure_token()
        return res

    def _shopee_ensure_token(self):
        """Ensure an omni.shopee.token row exists for this store."""
        self.ensure_one()
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.id)], limit=1)
        if not token:
            token = self.env['omni.shopee.token'].sudo().create({'store_id': self.id})
        return token

    def _omni_adapter_class(self):
        self.ensure_one()
        if self.channel == 'shopee':
            return ShopeeAPIClient
        return super()._omni_adapter_class()

    @api.private
    def _omni_adapter_settings(self) -> dict:
        self.ensure_one()
        self.check_access('read')
        store = self.sudo()
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.id)], limit=1)
        return {
            'partner_id': store.shopee_partner_id or '',
            'partner_key': store.shopee_partner_key or '',
            'push_partner_key': store.shopee_push_partner_key or '',
            'shop_id': store.shopee_shop_id or '',
            'shop_name': store.shopee_shop_name or '',
            'api_endpoint': store.shopee_endpoint or 'production_singapore',
            'key': (token.access_token if token else '') or '',
            'refresh_token': (token.refresh_token if token else '') or '',
            'access_token_expiration_date': (
                fields.Datetime.to_string(token.token_expire_datetime) if token and token.token_expire_datetime else ''
            ),
        }

    def _omni_reraise_if_transient(self, ex: Exception) -> None:
        if self.channel == 'shopee':
            if is_transient_error(ex):
                if self.env.context.get('job_uuid'):
                    raise RetryableJobError(str(ex)) from ex
                raise ex
        return super()._omni_reraise_if_transient(ex)

    @api.private
    def _shopee_store_tokens(self, values: dict):
        """Store rotated tokens into omni.shopee.token."""
        self.ensure_one()
        self.check_access('read')
        token = self._shopee_ensure_token()
        vals = {}
        if 'key' in values or 'access_token' in values:
            vals['access_token'] = values.get('key') or values.get('access_token') or False
        if 'refresh_token' in values:
            vals['refresh_token'] = values['refresh_token'] or False
        if 'access_token_expiration_date' in values:
            exp = values['access_token_expiration_date']
            vals['token_expire_datetime'] = fields.Datetime.from_string(exp) if exp else False
        elif 'token_expire_datetime' in values:
            vals['token_expire_datetime'] = values['token_expire_datetime']
        token.write(vals)

    @api.private
    @contextmanager
    def _shopee_token_session(self):
        """Hold advisory lock on independent cursor for serializing token refresh across workers."""
        self.ensure_one()
        self.check_access('read')
        token_id = self._shopee_ensure_token().id

        with self.env.registry.cursor() as lock_cr:
            lock_cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', (const.TOKEN_LOCK_NAMESPACE, self.id))
            with self.env.registry.cursor() as token_cr:
                token_env = self.env(cr=token_cr)
                token_rec = token_env['omni.shopee.token'].sudo().browse(token_id)
                try:
                    yield token_rec
                    token_cr.commit()
                except Exception:
                    token_cr.rollback()
                    raise

    def get_settings_value(self, key: str):
        """Compatibility helper for retrieving settings by legacy key."""
        self.ensure_one()
        settings = self._omni_adapter_settings()
        return settings.get(key)

    def set_settings_value(self, key: str, value):
        """Compatibility helper for updating settings by legacy key."""
        self.ensure_one()
        if key in ('key', 'refresh_token', 'access_token_expiration_date'):
            self._shopee_store_tokens({key: value})
        elif key == 'shop_id':
            self.sudo().shopee_shop_id = value
        elif key == 'shop_name':
            self.sudo().shopee_shop_name = value
        elif key == 'partner_id':
            self.sudo().shopee_partner_id = value
        elif key == 'partner_key':
            self.sudo().shopee_partner_key = value
        elif key == 'push_partner_key':
            self.sudo().shopee_push_partner_key = value
        elif key == 'api_endpoint':
            self.sudo().shopee_endpoint = value

    def _shopee_cancel_messages(self, order, reference):
        """Extensible cancellation message hook."""
        del order
        return {
            'blocked_body': Markup(self.env._(
                "⚠️ <b>CẢNH BÁO TỪ SHOPEE:</b> Shopee đã hủy đơn hàng %(ref)s, "
                "nhưng Phiếu xuất kho đã HOÀN THÀNH. Vui lòng kiểm tra khẩn cấp và giữ lại kiện hàng!",
                ref=reference,
            )),
            'blocked_note': self.env._(
                "Khách hủy đơn %(ref)s trên Shopee nhưng kho đã đóng hàng. Kiểm tra giữ hàng khẩn cấp!",
                ref=reference,
            ),
            'blocked_summary': self.env._("Shopee Hủy Đơn: %(ref)s", ref=reference),
            'cancelled_body': Markup(self.env._(
                "ℹ️ Đơn hàng và Phiếu xuất kho đã được tự động HỦY "
                "theo thông báo hủy từ Shopee (Mã: <code>%(ref)s</code>).",
                ref=reference,
            )),
        }

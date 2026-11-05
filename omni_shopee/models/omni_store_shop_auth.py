# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,abstract-method
# pylint: disable=import-error,no-name-in-module,consider-merging-classes-inherited
"""Shopee shop authorization expiry check, notifications, and alert management."""

from datetime import datetime, timedelta, timezone
import logging
import psycopg2.errors
import requests

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const
from ..exceptions import ShopeeAPIError, ShopeeAuthError

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Extend omni.store with Shopee shop authorization tracking and alerts."""

    _inherit = 'omni.store'

    shopee_auth_expire_datetime = fields.Datetime(
        string='Uỷ quyền shop hết hạn',
        readonly=True,
        copy=False,
        tracking=True,
    )
    shopee_auth_checked_datetime = fields.Datetime(
        string='Kiểm uỷ quyền lần cuối',
        readonly=True,
        copy=False,
    )
    shopee_auth_state = fields.Selection(
        [
            ('ok', 'Còn hạn'),
            ('expiring', 'Sắp hết hạn'),
            ('expired', 'Đã hết hạn'),
            ('unknown', 'Chưa rõ'),
        ],
        string='Uỷ quyền shop',
        compute='_compute_shopee_auth_state',
    )
    shopee_alert_user_id = fields.Many2one(
        'res.users',
        string='Người nhận cảnh báo Shopee',
        copy=False,
        check_company=True,
    )

    @api.depends('shopee_auth_expire_datetime')
    def _compute_shopee_auth_state(self):
        now = fields.Datetime.now()
        for rec in self:
            expire = rec.shopee_auth_expire_datetime
            if not expire:
                rec.shopee_auth_state = 'unknown'
            elif expire <= now:
                rec.shopee_auth_state = 'expired'
            elif expire <= now + timedelta(days=const.SHOP_AUTH_WARN_DAYS):
                rec.shopee_auth_state = 'expiring'
            else:
                rec.shopee_auth_state = 'ok'

    @api.private
    def _omni_checkpoint_fields(self) -> set[str]:
        fields_set = super()._omni_checkpoint_fields()
        if self.channel == 'shopee':
            fields_set.update({
                'shopee_auth_expire_datetime',
                'shopee_auth_checked_datetime',
                'shopee_auth_state',
                'shopee_alert_user_id',
            })
        return fields_set

    def _shopee_record_shop_auth(self, expire_time, user=None):
        self.ensure_one()
        vals = {'shopee_auth_checked_datetime': fields.Datetime.now()}
        if expire_time:
            vals['shopee_auth_expire_datetime'] = datetime.fromtimestamp(
                int(expire_time), tz=timezone.utc
            ).replace(tzinfo=None)
        if user and not self.shopee_alert_user_id:
            vals['shopee_alert_user_id'] = user.id
        self.sudo().write(vals)

    @api.private
    def _omni_alert(self, summary: str, note: str, key: str):
        if self.channel == 'shopee':
            self.ensure_one()
            self.check_access('read')
            existing = self.activity_ids.filtered(lambda a: a.omni_alert_key == key)
            if existing:
                return None
            user = (
                self.shopee_alert_user_id
                or self.alert_user_ids[:1]
                or self.create_uid
                or self.user_id
                or self.env.user
            )
            self.env.flush_all()
            try:
                with self.env.cr.savepoint():
                    act = self.sudo().activity_schedule(
                        act_type_xmlid='mail.mail_activity_data_warning',
                        summary=summary,
                        note=note,
                        user_id=user.id,
                        omni_alert_key=key,
                    )
                    self.env.flush_all()
                    return act
            except psycopg2.errors.UniqueViolation as ex:
                if ex.diag.constraint_name == 'mail_activity_omni_unique_alert_key':
                    return None
                raise
        return super()._omni_alert(summary, note, key)

    def _shopee_warn_auth(self, note):
        self._omni_alert(
            summary=const.SHOP_AUTH_ACTIVITY_SUMMARY,
            note=note,
            key='shopee_shop_auth',
        )

    @api.model
    def _cron_shopee_shop_auth_check(self):
        stores = self.search([('channel', '=', 'shopee'), ('state', '=', 'active')])
        for store in stores:
            try:
                with self.env.cr.savepoint():
                    store._shopee_check_shop_auth()
            except Exception:  # pylint: disable=broad-exception-caught
                _logger.exception('Shopee "%s": shop authorisation check failed', store.name)

    def _shopee_check_shop_auth(self):
        self.ensure_one()
        try:
            expire = self.adapter.get_shop_auth_expiry()
        except ShopeeAuthError as ex:
            return self._shopee_warn_auth(
                self.env._(
                    'Uỷ quyền shop đã hết hạn hoặc bị thu hồi (%s). '
                    'Chạy lại "Kết nối Shopee" trên cửa hàng bằng tài khoản chủ shop.',
                    ex.error_code,
                )
            )
        except ShopeeAPIError as ex:
            if ex.base_code in const.AUTH_ERROR_CODES:
                return self._shopee_warn_auth(
                    self.env._(
                        'Uỷ quyền shop đã hết hạn hoặc bị thu hồi (%s). '
                        'Chạy lại "Kết nối Shopee" trên cửa hàng bằng tài khoản chủ shop.',
                        ex.base_code,
                    )
                )
            _logger.warning('Shopee "%s": shop authorisation not checked: %s', self.name, ex)
            return None
        except (requests.exceptions.RequestException, UserError, RetryableJobError) as ex:
            _logger.warning('Shopee "%s": shop authorisation not checked: %s', self.name, ex)
            return None

        self._shopee_record_shop_auth(expire)
        if self.shopee_auth_state in ('expiring', 'expired'):
            self._shopee_warn_auth(
                self.env._(
                    'Uỷ quyền shop hết hạn lúc %(when)s (UTC). '
                    'Gia hạn bằng "Kết nối Shopee" trên cửa hàng, đăng nhập tài khoản chủ shop.',
                    when=self.shopee_auth_expire_datetime,
                )
            )
        return None

    def action_shopee_authorize(self):
        """Open Shopee authorization wizard with only default_store_id in context."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('Shopee Authentication'),
            'res_model': 'omni.shopee.auth.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_store_id': self.id,
            },
        }

    def get_integration_lang_code(self):
        """Language code compatibility helper."""
        self.ensure_one()
        return self._omni_get_lang().code

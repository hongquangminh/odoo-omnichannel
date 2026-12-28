# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,abstract-method,consider-merging-classes-inherited
# pylint: disable=import-error,no-name-in-module
"""Shopee shop authorization expiry check, notifications, and alert management."""

from datetime import datetime, timedelta, timezone
import logging
import requests

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const
from ..exceptions import ShopeeAPIError, ShopeeAuthError, format_safe_error

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Extend omni.store with Shopee shop authorization tracking and alerts."""

    _inherit = 'omni.store'

    shopee_auth_expire_datetime = fields.Datetime(
        string='Shop Authorization Expires at',
        readonly=True,
        copy=False,
        tracking=True,
    )
    shopee_auth_checked_datetime = fields.Datetime(
        string='Last Authorization Check',
        readonly=True,
        copy=False,
    )
    shopee_auth_state = fields.Selection(
        [
            ('ok', 'Valid'),
            ('expiring', 'Expiring Soon'),
            ('expired', 'Expired'),
            ('unknown', 'Unknown'),
        ],
        string='Shop Authorization',
        compute='_compute_shopee_auth_state',
    )

    shopee_token_ids = fields.One2many(
        'omni.shopee.token', 'store_id', groups='omni_core.group_omni_manager',
    )
    shopee_token_state = fields.Selection(
        [('missing', 'Missing'), ('valid', 'Valid'), ('expired', 'Expired'), ('unknown', 'Unknown')],
        string='Access Token Status', compute='_compute_shopee_token_status', groups='omni_core.group_omni_manager',
    )
    shopee_token_expiry = fields.Datetime(
        string='Access Token Expires at', compute='_compute_shopee_token_status', groups='omni_core.group_omni_manager',
    )

    @api.depends('shopee_token_ids.access_token', 'shopee_token_ids.token_expire_datetime')
    def _compute_shopee_token_status(self):
        now = fields.Datetime.now()
        for store in self:
            token = store.shopee_token_ids
            expiry = token.token_expire_datetime
            store.shopee_token_expiry = expiry
            if not token.access_token:
                store.shopee_token_state = 'missing'
            elif not expiry:
                store.shopee_token_state = 'unknown'
            else:
                store.shopee_token_state = 'expired' if expiry <= now else 'valid'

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
            })
        return fields_set

    @api.private
    def _shopee_record_shop_auth(self, expire_time, user=None):
        self.ensure_one()
        self.check_access('read')
        vals = {'shopee_auth_checked_datetime': fields.Datetime.now()}
        if expire_time:
            vals['shopee_auth_expire_datetime'] = datetime.fromtimestamp(
                int(expire_time), tz=timezone.utc
            ).replace(tzinfo=None)
        if user and not self.alert_user_ids:
            vals['alert_user_ids'] = [fields.Command.link(user.id)]
        # sudo: technical write to update store OAuth metadata/expiry after callback verification.
        self.sudo().write(vals)

    @api.private
    def _omni_alert_user(self, key: str):
        self.ensure_one()
        if self.channel == 'shopee' and key == 'shopee_shop_auth':
            admin_user = self.env.ref('base.user_admin', raise_if_not_found=False) or self.env.user
            return self.alert_user_ids[:1] or self.create_uid or admin_user
        return super()._omni_alert_user(key)

    def _shopee_is_auth_error(self, ex):
        """Return True when ``ex`` indicates expired or revoked Shopee shop authorization."""
        return isinstance(ex, ShopeeAuthError) or (
            isinstance(ex, ShopeeAPIError) and ex.base_code in const.AUTH_ERROR_CODES
        )

    def _shopee_warn_auth_error(self, ex):
        """Schedule a deduplicated auth-expired activity for ``ex``."""
        code = getattr(ex, 'error_code', None) or getattr(ex, 'base_code', None) or type(ex).__name__
        return self._shopee_warn_auth(
            self.env._(
                'Shop authorization has expired or been revoked (%s). Run "Connect Shopee" again on the store'
                ' as the shop owner.',
                code,
            )
        )

    def _shopee_warn_auth(self, note):
        self._omni_alert(
            summary=self.env._(const.SHOP_AUTH_ACTIVITY_SUMMARY),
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
                    'Shop authorization has expired or been revoked (%s). Run "Connect Shopee" again on the store'
                    ' as the shop owner.',
                    ex.error_code,
                )
            )
        except ShopeeAPIError as ex:
            if ex.base_code in const.AUTH_ERROR_CODES:
                return self._shopee_warn_auth(
                    self.env._(
                        'Shop authorization has expired or been revoked (%s). Run "Connect Shopee" again on the '
                        'store as the shop owner.',
                        ex.base_code,
                    )
                )
            _logger.warning('Shopee "%s": shop authorisation not checked: %s', self.name, ex)
            return None
        except RetryableJobError as ex:
            _logger.warning('Shopee "%s": shop authorisation not checked: %s', self.name, ex)
            return None
        except (requests.exceptions.RequestException, UserError) as ex:
            _logger.warning('Shopee "%s": shop authorisation not checked: %s', self.name, format_safe_error(ex))
            return None

        self._shopee_record_shop_auth(expire)
        if self.shopee_auth_state in ('expiring', 'expired'):
            self._shopee_warn_auth(
                self.env._(
                    'Shop authorization expires at %(when)s (UTC). Renew using "Connect Shopee" on the store and '
                    'sign in as the shop owner.',
                    when=self.shopee_auth_expire_datetime,
                )
            )
        return None

    def _shopee_clear_oauth(self):
        self.ensure_one()
        self._shopee_lock_oauth_tokens()
        self._shopee_store_tokens(dict.fromkeys(const.TOKEN_SETTING_KEYS, False))
        self.write({
            'shopee_shop_id': False, 'shopee_shop_name': False,
            'shopee_auth_expire_datetime': False, 'shopee_auth_checked_datetime': False,
        })

    def _shopee_lock_oauth_tokens(self):
        # Serialize with token refresh while keeping stores and tokens in the callback transaction.
        for store_id in sorted(self.ids):
            self.env.cr.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', (const.TOKEN_LOCK_NAMESPACE, store_id))
            if not self.env.cr.fetchone()[0]:
                raise UserError(self.env._('Shopee tokens are being refreshed. Please restart authorization.'))

    def action_shopee_authorize(self):
        """Open the authorization wizard for this Store."""
        self.ensure_one()
        self.check_access('write')
        if self.channel != 'shopee':
            raise UserError(self.env._('Only Shopee stores can be authorized via Shopee OAuth.'))
        action = self.env['ir.actions.actions']._for_xml_id('omni_shopee.action_omni_shopee_auth_wizard')
        return dict(action, context={
            'default_store_id': self.id, 'default_channel_account_id': self.channel_account_id.id,
        })

    def _check_shopee_uat_access(self):
        self.ensure_one()
        if not (
            self.env.user.has_group('omni_core.group_omni_manager')
            and self.env.user.has_group('base.group_no_one')
        ):
            raise AccessError(self.env._('Only Omnichannel Administrators in debug mode can paste Shopee tokens.'))
        self.check_access('write')
        if self.channel != 'shopee':
            raise UserError(self.env._('Only Shopee stores can accept a pasted access token.'))

    def action_shopee_paste_token(self):
        """Open the debug-only Shopee token form."""
        self._check_shopee_uat_access()
        self.channel_account_id._shopee_authorization_client()
        action = self.env['ir.actions.actions']._for_xml_id('omni_shopee.action_omni_shopee_paste_token')
        return dict(action, context={'default_store_id': self.id, 'default_shopee_shop_id': self.shopee_shop_id})

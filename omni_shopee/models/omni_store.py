# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member
# pylint: disable=too-many-return-statements,except-pass,no-name-in-module
"""Shopee channel extension on omni.store."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
from markupsafe import Markup
import psycopg2.errors
import requests

from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import SQL
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from .. import const
from ..exceptions import ShopeeAPIError, ShopeeResponseFormatError, ShopeeTokenBusy, is_transient_error
from ..shopee_api import ShopeeAPIClient

_logger = logging.getLogger(__name__)

SHOPEE_ENDPOINT_SELECTION = [
    ('production_singapore', 'Production Singapore'),
    ('production_china', 'Production China'),
    ('production_brazil', 'Production Brazil'),
    ('test', 'Test'),
    ('test_china', 'Test China'),
]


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
        selection=SHOPEE_ENDPOINT_SELECTION,
        default='production_singapore',
        string='Shopee API Endpoint',
    )

    _shopee_shop_id_uniq = models.Constraint(
        'UNIQUE (shopee_shop_id)',
        'Shopee Shop ID must be unique across the entire database.',
    )

    shopee_webhook_order_status = fields.Boolean(
        default=True,
        string='Shopee Order Status Webhook',
    )
    shopee_webhook_tracking = fields.Boolean(
        default=True,
        string='Shopee Tracking Webhook',
    )
    shopee_handover_mode = fields.Selection(
        selection=[
            ('auto', 'Automatic (Prefer Dropoff, fallback Pickup)'),
            ('dropoff', 'Dropoff Only (Seller brings to carrier branch)'),
            ('pickup', 'Pickup Only (Carrier collects at warehouse)'),
        ],
        default='auto',
        required=True,
    )
    shopee_sale_tax_id = fields.Many2one(
        comodel_name='account.tax',
        string='Shopee Sales VAT (Tax Included)',
        check_company=True,
        domain=[('type_tax_use', '=', 'sale'), ('amount_type', '=', 'percent')],
        help=('Tax for product, discount, seller voucher and shipping lines on Shopee orders when Shopee does not '
              'provide tax. Must be a percentage-based sales tax included in the price. Leave empty to keep lines '
              'tax-free as before.'),
    )

    def _shopee_vat_tax_error(self, tax, allow_zero=False):
        """Return why ``tax`` cannot be used on this store's Shopee lines, or False when it can.

        ``allow_zero`` accepts a 0% tax (0%, KCT, KKKNT) without the tax-included flag or a tax account.
        """
        self.ensure_one()
        zero_ok = allow_zero and tax.amount_type == 'percent' and not tax.amount
        if tax.type_tax_use != 'sale':
            return self.env._('Tax %(tax)s must be a sales tax.', tax=tax.display_name)
        if tax.amount_type != 'percent':
            return self.env._('Tax %(tax)s must be percentage-based.', tax=tax.display_name)
        if not tax.price_include and not zero_ok:
            return self.env._(
                'Tax %(tax)s must be included in the price: Shopee prices include tax.',
                tax=tax.display_name,
            )
        if self.company_id and tax.company_id != self.company_id:
            return self.env._(
                'Tax %(tax)s does not belong to company %(co)s.',
                tax=tax.display_name,
                co=self.company_id.name,
            )
        if not zero_ok and any(
            ln.repartition_type == 'tax' and not ln.account_id
            for ln in tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids
        ):
            return self.env._(
                'Tax %(tax)s is missing a tax account on an invoice or refund repartition line: duplicate the'
                ' verified 8%% tax instead of creating a new one.',
                tax=tax.display_name,
            )
        return False

    @api.constrains('shopee_sale_tax_id', 'company_id')
    def _check_shopee_sale_tax(self):
        for rec in self:
            tax = rec.shopee_sale_tax_id
            if tax and (msg := rec._shopee_vat_tax_error(tax)):
                raise ValidationError(msg)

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
                store._shopee_ensure_order_states()
        return stores

    def write(self, vals):
        legacy_fields = vals.keys() & {
            'shopee_partner_id', 'shopee_partner_key', 'shopee_push_partner_key', 'shopee_endpoint',
        }
        if legacy_fields:
            self.check_access('write')
            if any(
                (store.channel_account_id or vals.get('channel_account_id'))
                and any(
                    (store[field] or False) != (self._fields[field].convert_to_cache(vals[field], store) or False)
                    for field in legacy_fields
                )
                for store in self.sudo()
            ):
                raise UserError(self.env._('Edit Shopee credentials on the linked Channel Account.'))
        res = super().write(vals)
        if vals.get('channel') == 'shopee':
            for store in self:
                store._shopee_ensure_token()
                store._shopee_ensure_order_states()
        return res

    @api.constrains('state', 'channel', 'shopee_shop_id')
    def _check_shopee_sync_owner(self):
        """Prevent activation/rebinding to an active standard Shopee connector.

        The optional model is queried under sudo so company rules and missing
        Enterprise ACLs cannot hide a conflicting shop. No credentials are read.
        """
        if 'shopee.shop' not in self.env:
            return
        for store in self:
            if store.channel != 'shopee' or store.state != 'active' or not store.shopee_shop_id:
                continue
            try:
                shop_identifier = int(store.shopee_shop_id)
            except ValueError:
                # The standard connector uses an Integer identifier, so a
                # non-numeric value cannot refer to one of its shops.
                continue
            # sudo: see docstring — company rules / missing Enterprise ACLs must not hide a conflict.
            if self.env['shopee.shop'].sudo().search_count([
                ('shop_identifier', '=', shop_identifier), ('active', '=', True),
            ], limit=1):
                raise UserError(self.env._(
                    'Cannot activate Shopee synchronization: shop %(shop_id)s is already synchronized '
                    'by sale_shopee. Archive the shop in sale_shopee before activating omni_shopee.',
                    shop_id=store.shopee_shop_id,
                ))

    @api.private
    def _shopee_ensure_token(self):
        """Ensure an omni.shopee.token row exists for this store."""
        self.ensure_one()
        self.check_access('read')
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.id)], limit=1)
        if not token:
            token = self.env['omni.shopee.token'].sudo().create({'store_id': self.id})
        return token

    @api.private
    def _shopee_ensure_order_states(self):
        """Ensure default order states exist for Shopee store."""
        self.ensure_one()
        existing_codes = set(self.env['omni.order.state'].search([
            ('store_id', '=', self.id),
        ]).mapped('code'))
        state_vals = []
        for seq, item in enumerate(const.SHOPEE_ORDER_STATUSES, start=1):
            code = item['id']
            if code not in existing_codes:
                state_vals.append({
                    'store_id': self.id,
                    'code': code,
                    'name': item['name'],
                    'sequence': seq * 10,
                })
        if state_vals:
            self.env['omni.order.state'].create(state_vals)

    def _omni_adapter_class(self):
        self.ensure_one()
        if self.channel == 'shopee':
            return ShopeeAPIClient
        return super()._omni_adapter_class()

    def _omni_get_adapter(self):
        self.ensure_one()
        if self.channel == 'shopee':
            settings = self._omni_adapter_settings()
            adapter = ShopeeAPIClient(settings)
            adapter.store = self
            adapter.env = self.env
            return adapter
        return super()._omni_get_adapter()

    @api.private
    def _omni_adapter_settings(self) -> dict:
        self.ensure_one()
        self.check_access('read')
        store = self.sudo()
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.id)], limit=1)
        account = store.channel_account_id
        return {
            'partner_id': (account.partner_id if account else store.shopee_partner_id) or '',
            'partner_key': (
                account._get_partner_key() if account else (store.shopee_partner_key or '')
            ),
            'push_partner_key': (
                account._get_push_partner_key() if account else (store.shopee_push_partner_key or '')
            ),
            'shop_id': store.shopee_shop_id or '',
            'shop_name': store.shopee_shop_name or '',
            'api_endpoint': (account.api_endpoint if account else store.shopee_endpoint) or 'production_singapore',
            'key': (token.access_token if token else '') or '',
            'refresh_token': (token.refresh_token if token else '') or '',
            'access_token_expiration_date': (
                fields.Datetime.to_string(token.token_expire_datetime) if token and token.token_expire_datetime else ''
            ),
        }

    @api.private
    def _shopee_shop_id_taken(self, shop_id: str) -> bool:
        """Check whether shop_id is bound to another store in any company.

        Enforces caller's read access on self before elevated lookup across companies.
        """
        self.ensure_one()
        self.sudo(False).check_access('read')
        if not shop_id:
            return False
        return bool(
            self.sudo().with_context(active_test=False).search_count([
                ('id', '!=', self.id),
                ('shopee_shop_id', '=', str(shop_id)),
            ])
        )

    def _omni_reraise_if_transient(self, ex: Exception) -> None:
        if self.channel == 'shopee':
            if isinstance(ex, RetryableJobError):
                raise ex
            if isinstance(ex, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
                msg = f"Shopee transient network error: [{ex.__class__.__name__}]"
                if self.env.context.get('job_uuid'):
                    raise RetryableJobError(msg) from None
                raise UserError(msg) from None
            if is_transient_error(ex):
                if self.env.context.get('job_uuid'):
                    raise RetryableJobError(str(ex)) from ex
                msg = str(ex).replace(' Retrying...', '').replace('. Retrying...', '.')
                raise UserError(msg) from ex
        return super()._omni_reraise_if_transient(ex)

    @api.private
    def _shopee_store_tokens(self, values: dict):
        """Store rotated tokens into omni.shopee.token."""
        self.ensure_one()
        self.check_access('read')
        token = self._shopee_ensure_token()
        token._write_tokens(values)

    @api.private
    @contextmanager
    def _shopee_token_session(self, nowait: bool = False):
        """Hold advisory lock on independent cursor for serializing token refresh across workers.

        With nowait, take the lock without blocking and raise ShopeeTokenBusy when another
        transaction holds it, so the inventory dispatcher can rotate to the next shop.
        """
        self.ensure_one()
        self.check_access('read')
        token_id = self._shopee_ensure_token().id

        with self.env.registry.cursor() as lock_cr:
            if nowait:
                lock_cr.execute(
                    'SELECT pg_try_advisory_xact_lock(%s, %s)',
                    (const.TOKEN_LOCK_NAMESPACE, self.id),
                )
                if not lock_cr.fetchone()[0]:
                    raise ShopeeTokenBusy()
            else:
                lock_cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', (const.TOKEN_LOCK_NAMESPACE, self.id))
            with self.env.registry.cursor() as token_cr:
                token_cr.execute("SET LOCAL lock_timeout = '2s'")
                token_env = self.env(cr=token_cr)
                token_rec = token_env['omni.shopee.token'].sudo().browse(token_id)
                try:
                    yield token_rec
                    token_cr.commit()
                except Exception:
                    token_cr.rollback()
                    raise

    def _omni_is_importable_status(self, status) -> bool:
        """Shopee importable status filter hook."""
        self.ensure_one()
        if self.channel == 'shopee':
            if isinstance(status, (list, tuple, set)):
                return any(s in const.ORDER_STATUSES_TO_SYNC for s in status)
            return status in const.ORDER_STATUSES_TO_SYNC
        return super()._omni_is_importable_status(status)

    def _shopee_format_status_time(self, update_time):
        """Format Shopee timestamp (int, float, str, datetime) to naive UTC datetime."""
        if not update_time or isinstance(update_time, bool):
            return False
        if isinstance(update_time, (int, float)):
            try:
                ts = float(update_time)
                if ts > 1e11:  # ms timestamp
                    ts /= 1000.0
                return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
            except (ValueError, OverflowError, OSError):
                return False
        if isinstance(update_time, str):
            try:
                ts = float(update_time)
                if ts > 1e11:
                    ts /= 1000.0
                return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
            except (ValueError, OverflowError, OSError):
                pass
            try:
                return fields.Datetime.to_datetime(update_time)
            except (ValueError, TypeError):
                return False
        if isinstance(update_time, datetime):
            if update_time.tzinfo:
                return update_time.astimezone(timezone.utc).replace(tzinfo=None)
            return update_time
        return False

    def shopee_has_unchanged_input_record(self, order_sn, order_status):
        """Return True if this store already has an input record for ``order_sn`` with the same status."""
        self.ensure_one()
        existing = self.env['omni.input.record'].search([
            ('store_id', '=', self.id),
            ('name', '=', str(order_sn)),
        ], limit=1)
        if not existing:
            return False
        old_status = (existing._to_dict() or {}).get('order_status')
        return not order_status or order_status == old_status

    def _omni_create_input_record(self, order: dict):
        """Override to update existing input records and apply status transitions on polling."""
        self.ensure_one()
        if self.channel != 'shopee':
            return super()._omni_create_input_record(order)

        name = str(order.get('id') or order.get('order_sn') or order.get('name') or order.get('code') or '')
        if not name:
            return super()._omni_create_input_record(order)
        if self._shopee_cutover_gate(order, name):
            return self.env['omni.input.record']

        existing = self.env['omni.input.record'].search([
            ('store_id', '=', self.id),
            ('name', '=', name),
        ], limit=1)
        if not existing:
            return super()._omni_create_input_record(order)

        new_data = self._omni_unwrap_order_data(order)
        new_status = (new_data or {}).get('order_status')
        old_data = existing._to_dict()
        old_status = (old_data or {}).get('order_status')
        if not new_status or new_status == old_status:
            return existing

        if not existing.order_id:
            existing.raw_data = new_data
            return existing

        update_time = (new_data or {}).get('update_time')
        status_applied = False
        try:
            with self.env.cr.savepoint():
                status_applied = self._shopee_process_order_status_webhook(
                    existing.name, new_status, update_time=update_time, allow_detail_fallback=False,
                )
        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._omni_reraise_if_transient(ex)
            if isinstance(ex, (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable,
                               psycopg2.errors.DeadlockDetected)):
                raise
            _logger.exception(
                'Shopee "%s": polled status %s for order %s could not be applied',
                self.name, new_status, existing.name,
            )
            self._shopee_flag_status_failure(existing, new_status, ex)
            status_applied = False

        if status_applied:
            existing.raw_data = new_data
        else:
            if not self.env['mail.activity'].search_count([
                ('res_model', '=', existing.order_id._name),
                ('res_id', '=', existing.order_id.id),
                ('omni_alert_key', '=', 'shopee_status_update_error'),
            ]):
                err = existing.order_id.omni_state_error or self.env._(
                    'Could not apply Shopee status %(status)s',
                    status=new_status,
                )
                self._shopee_flag_status_failure(existing, new_status, err)

        return existing

    def _shopee_flag_status_failure(self, input_record, status, error):
        """Post a single activity on the order when a polled status transition fails."""
        self.ensure_one()
        order = input_record.order_id
        if not order:
            return
        summary = self.env._('Shopee Status Update Error: %(name)s', name=input_record.name)
        if self.env['mail.activity'].search_count([
            ('res_model', '=', order._name),
            ('res_id', '=', order.id),
            ('omni_alert_key', '=', 'shopee_status_update_error'),
        ]):
            return
        self.env['mail.activity'].create({
            'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id,
            'note': self.env._(
                'Could not apply Shopee status %(status)s: %(error)s',
                status=status,
                error=error,
            ),
            'res_id': order.id,
            'res_model_id': self.env['ir.model']._get_id(order._name),
            'user_id': order.user_id.id or self.env.uid,
            'summary': summary,
            'omni_alert_key': 'shopee_status_update_error',
        })

    def _shopee_cancel_messages(self, order, reference):
        """Extensible cancellation message hook."""
        del order
        return {
            'blocked_body': Markup(self.env._(
                '⚠️ <b>WARNING FROM SHOPEE:</b> Shopee cancelled order %s, but the delivery is already DONE. '
                'Urgently check and hold the shipment!'
            )) % reference,
            'blocked_note': self.env._(
                'The buyer cancelled order %s on Shopee but the warehouse has already packed it. Urgently check '
                'and hold the shipment!',
                reference,
            ),
            'blocked_summary': self.env._('Shopee Order Cancellation: %s', reference),
            'cancelled_body': Markup(self.env._(
                "ℹ️ The order and delivery have been automatically CANCELLED following Shopee's cancellation "
                'notice (Code: <code>%s</code>).'
            )) % reference,
        }

    def _shopee_safe_cancel(self, order, reference):
        """Cancel an order after a Shopee cancellation, unless goods already left the warehouse."""
        self.ensure_one()
        if order.state == 'cancel':
            return 'already_cancelled'

        messages = self._shopee_cancel_messages(order, reference)

        if hasattr(order, 'picking_ids'):
            pickings = order.picking_ids.filtered(lambda p: p.state != 'cancel')
        else:
            pickings = self.env['stock.picking']
        if any(p.state == 'done' for p in pickings):
            summary = messages['blocked_summary']
            if not self.env['mail.activity'].search_count([
                ('res_model', '=', order._name),
                ('res_id', '=', order.id),
                ('omni_alert_key', '=', 'shopee_order_cancellation'),
            ]):
                order.message_post(
                    body=messages['blocked_body'],
                    message_type='notification',
                    subtype_xmlid='mail.mt_comment',
                )
                self.env['mail.activity'].create({
                    'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id,
                    'note': messages['blocked_note'],
                    'res_id': order.id,
                    'res_model_id': self.env['ir.model']._get_id(order._name),
                    'user_id': order.user_id.id or self.env.uid,
                    'summary': summary,
                    'omni_alert_key': 'shopee_order_cancellation',
                })
            return 'blocked_done'

        pickings.action_cancel()
        if getattr(order, 'locked', False):
            order.action_unlock()
        order.with_context(disable_cancel_warning=True)._action_cancel()
        order.message_post(
            body=messages['cancelled_body'],
            message_type='notification',
            subtype_xmlid='mail.mt_comment',
        )
        return 'cancelled'

    def _reset_channel_account_authorization(self):
        stores = self.filtered(lambda store: store.channel == 'shopee')
        # Use the refresh lock and hold it until the credential change and token reset commit together.
        for store_id in sorted(stores.ids):
            self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', (const.TOKEN_LOCK_NAMESPACE, store_id))
        result = super()._reset_channel_account_authorization()
        if stores:
            tokens = self.env['omni.shopee.token'].sudo().search([('store_id', 'in', stores.ids)])
            tokens.write(dict.fromkeys(('access_token', 'refresh_token', 'token_expire_datetime'), False))
            stores.write({'shopee_auth_expire_datetime': False})
        return result

    @api.private
    def _shopee_push_secret(self):
        self.ensure_one()
        account = self.channel_account_id
        if account:
            return account._get_push_partner_key() if account.exists() else ''
        return self.shopee_push_partner_key or self.shopee_partner_key or ''

    def get_base_url_config(self):
        """Return public base URL configured for web client."""
        self.ensure_one()
        base_url = self.env['ir.config_parameter'].sudo().get_str('web.base.url') or self.get_base_url() or ''
        return base_url.rstrip('/')

    def _shopee_webhook_handlers(self):
        """{push_code: (topic, label, method_name)}. Extend with super() to support more codes."""
        return {
            3: ('order_status_update', 'Order Status Update', '_shopee_process_order_status_webhook'),
            4: ('order_tracking_no', 'Order Tracking No', '_shopee_process_tracking_webhook'),
        }

    def _retrieve_webhook_routes(self):
        if self.channel == 'shopee':
            return {'webhook': [(label, topic) for topic, label, _method in self._shopee_webhook_handlers().values()]}
        return {'webhook': []}

    def _shopee_webhook_topic_muted(self, code):
        """Return True when this store ignores pushes of the given supported code."""
        self.ensure_one()
        handler = self._shopee_webhook_handlers().get(code)
        topic = handler[0] if handler else None
        return (topic == 'order_status_update' and not self.shopee_webhook_order_status) or (
            topic == 'order_tracking_no' and not self.shopee_webhook_tracking)

    def _shopee_webhook_job_kwargs(self, code, payload):
        if code == 3:
            return {
                'ordersn': payload.get('ordersn'),
                'status': payload.get('status'),
                'update_time': payload.get('update_time'),
            }
        if code == 4:
            return {
                'ordersn': payload.get('ordersn'),
                'tracking_no': payload.get('tracking_no'),
                'package_number': payload.get('package_number'),
                **({'refresh_tracking': True} if self.env.context.get('shopee_webhook_inbox') else {}),
            }
        return {}

    def _shopee_webhook_job_store(self, _code):
        # Order webhooks are unauthenticated and run as superuser in the store's company.
        return self.with_user(SUPERUSER_ID)

    def _shopee_dispatch_webhook_event(self, code, payload_data):
        """Queue the jobs for one push. Return False when handling is deferred.

        Any other outcome, including a deliberate ignore of an unusable payload, returns True. The durable inbox
        keeps a deferred event so it can be dispatched once the store, topic or job user is available.
        """
        self.ensure_one()
        if not self.is_active:
            return False
        try:
            code = int(code)
        except (TypeError, ValueError):
            _logger.info('Shopee "%s": ignoring push with invalid code %r', self.name, code)
            return True
        handler = self._shopee_webhook_handlers().get(code)
        if not handler:
            _logger.info('Shopee "%s": ignoring unsupported push code %s', self.name, code)
            return True
        topic, _label, method_name = handler
        if self._shopee_webhook_topic_muted(code):
            return False

        if not isinstance(payload_data, dict):
            _logger.info(
                'Shopee "%s": ignoring push code %s with non-dict payload type %s',
                self.name, code, type(payload_data).__name__,
            )
            return True

        store_job = self._shopee_webhook_job_store(code)
        if not store_job:
            return False
        digest = hashlib.sha1(json.dumps(payload_data, sort_keys=True, default=str).encode()).hexdigest()
        delayed = store_job.with_company(self.company_id).with_delay(
            channel='root.shopee',
            identity_key=f'shopee:{self.id}:{code}:{digest}',
            description=f'{self.name}: Shopee Webhook {topic}',
        )
        getattr(delayed, method_name)(**self._shopee_webhook_job_kwargs(code, payload_data))
        return True

    def _shopee_process_tracking_webhook(self, ordersn, tracking_no, package_number=None, *, refresh_tracking=False):
        self.ensure_one()
        if not ordersn or not tracking_no:
            return

        order = self.env['sale.order'].search([
            ('omni_store_id', '=', self.id),
            ('omni_external_ref', '=', ordersn),
        ], limit=1)
        if not order:
            order = self.env['sale.order']._omni_from_external(self, ordersn, raise_error=False)
        if not order:
            input_rec = self.env['omni.input.record'].search([
                ('store_id', '=', self.id),
                ('name', '=', ordersn),
            ], limit=1)
            if input_rec and input_rec.order_id:
                order = input_rec.order_id
            elif self._shopee_tracking_webhook_order_inflight(ordersn, input_rec):
                raise RetryableJobError(
                    f'Shopee tracking for {ordersn}: sale order not created yet, retrying.',
                    seconds=60,
                )
            else:
                return

        if refresh_tracking:
            # Serialise tracking jobs for this store and order while keeping the sale row free during HTTP.
            self.env.cr.execute(SQL(
                'SELECT pg_advisory_xact_lock(%s, hashtext(%s))',
                const.TRACKING_LOCK_NAMESPACE, f'{self.id}:{order.id}',
            ))
            detail = self.adapter.get_tracking_number(ordersn, package_number=package_number, timeout=5)
            tracking_no = detail.get('tracking_number') if isinstance(detail, dict) else None
            if not tracking_no:
                raise RetryableJobError('Shopee package tracking is unavailable', seconds=300)
            # A prior writer may have changed the row after this job took its repeatable-read snapshot.
            # Check before comparing tracking fields so PostgreSQL retries a stale transaction.
            self.env.cr.execute(SQL('SELECT id FROM sale_order WHERE id = %s FOR NO KEY UPDATE', order.id))

        if not order.omni_store_id:
            order.omni_store_id = self.id
        self._shopee_apply_tracking(order, tracking_no, package_number=package_number)

    def _shopee_tracking_webhook_order_inflight(self, ordersn, input_rec):
        """True when order import is still pending, so tracking push 4 should retry."""
        self.ensure_one()
        if input_rec and not input_rec.order_id and input_rec.state in ('draft', 'pending'):
            return True
        return bool(self.env['queue.job'].search_count([
            ('identity_key', '=', f'omni-import-order-{self.id}-{ordersn}'),
            ('state', 'in', ('pending', 'enqueued', 'started')),
        ]))

    def _shopee_apply_tracking(self, order, tracking_no, package_number=None, include_done=False):
        self.ensure_one()
        del package_number
        if not tracking_no:
            return

        old_tracking = order.omni_shopee_tracking_ref
        if old_tracking != tracking_no:
            order.omni_shopee_tracking_ref = tracking_no

        excluded_states = ('cancel',) if include_done else ('cancel', 'done')
        pickings = order.picking_ids.filtered(
            lambda p: p.state not in excluded_states and p.picking_type_code == 'outgoing'
        )
        for picking in pickings:
            if not picking.carrier_tracking_ref or (
                picking.state != 'done'
                and old_tracking != tracking_no
                and picking.carrier_tracking_ref == old_tracking
            ):
                picking.carrier_tracking_ref = tracking_no
                picking.message_post(
                    body=Markup(self.env._(
                        'Shopee tracking number updated to <code>%s</code> via webhook.'
                    )) % tracking_no,
                    message_type='notification',
                )

    def _omni_import_order_if_eligible(self, code, status, date_order=None, *, order_detail=None):
        if (self.channel == 'shopee' and self.orders_cut_off_datetime
                and (order_detail is not None
                     or (self.is_order_import_enabled and self._omni_is_importable_status(status)))):
            detail = self.adapter.get_order_detail(code) if order_detail is None else order_detail
            reason = self._shopee_cutover_gate(detail, str(code))
            if reason:
                return 'rejected', self.env['omni.input.record'], reason
            date_order = None  # only the raw Shopee timestamp determines eligibility
        return super()._omni_import_order_if_eligible(code, status, date_order)

    def _shopee_process_order_status_webhook(self, ordersn, status, update_time=None, *, allow_detail_fallback=True):
        """Process incoming order status webhook notification from Shopee."""
        self.ensure_one()
        if not ordersn or not status:
            return False

        order = self.env['sale.order'].search([
            ('omni_store_id', '=', self.id),
            ('omni_external_ref', '=', ordersn),
        ], limit=1)
        if not order:
            order = self.env['sale.order']._omni_from_external(self, ordersn, raise_error=False)
        if not order:
            input_rec = self.env['omni.input.record'].search([
                ('store_id', '=', self.id),
                ('name', '=', ordersn),
            ], limit=1)
            if input_rec and input_rec.order_id:
                order = input_rec.order_id

        if not order:
            if not self.is_order_import_enabled or not self._omni_is_importable_status(status):
                return False
            # Preserve webhook acknowledgement regardless of the import eligibility outcome.
            self._omni_import_order_if_eligible(ordersn, status, None)
            return False

        if not order.omni_store_id:
            order.omni_store_id = self.id
        if not order.omni_external_ref:
            order.omni_external_ref = ordersn
        dt = self._shopee_format_status_time(update_time)
        if allow_detail_fallback and not dt and order.omni_status_time:
            status, dt = self._shopee_resolve_untimed_status(order, ordersn)
            if not dt:
                return False
        return order.with_context(omni_external_ref=ordersn)._omni_set_status(status, dt)

    def _shopee_resolve_untimed_status(self, order, ordersn):
        """Fetch a status and timestamp together before replacing a dated status."""
        try:
            detail = self.adapter.get_order_detail(ordersn)
        except (RetryableJobError, ShopeeAPIError, ShopeeResponseFormatError, UserError,
                requests.exceptions.RequestException) as ex:
            self._omni_reraise_if_transient(ex)
            reason = type(ex).__name__
        else:
            status = detail.get('order_status')
            dt = self._shopee_format_status_time(detail.get('update_time'))
            if isinstance(status, str) and status.strip() and dt:
                return status, dt
            reason = 'missing or invalid order_status/update_time'

        _logger.warning('Shopee status fallback failed for sale order %s (%s)', order.id, reason)
        self._omni_alert(
            summary=self.env._('Shopee status could not be verified for order %s', order.name),
            note=self.env._(
                'The order status was kept. Check the current status in Shopee Seller Center.'
            ),
            key=f'shopee-status-detail-{order.id}',
        )
        return False, False

    def _shopee_export_tracking(self, pickings) -> bool:
        """Export tracking to Shopee for the pickings of a single sales order."""
        self.ensure_one()
        order = pickings.mapped('sale_id')
        if len(order) != 1:
            raise UserError(self.env._('Export tracking expects pickings from a single sales order.'))

        carrier = pickings.carrier_id[:1] or order.carrier_id
        tracking_data = [{'carrier': carrier.name}] if carrier else []

        order_sn = (
            order._omni_to_external(self)
            or order.omni_external_ref
            or order.client_order_ref
        )

        adapter = self._omni_get_adapter()
        result = adapter.export_tracking(
            order_sn,
            tracking_data,
            shopee_fulfillment_type=order.omni_shopee_fulfillment_type,
            shopee_handover_mode=self.shopee_handover_mode,
        )

        if result and isinstance(result, list):
            tracking_number = result[0].get('tracking')
            if tracking_number:
                for picking in pickings.filtered(
                    lambda p: not p.carrier_tracking_ref and p.picking_type_code == 'outgoing'
                ):
                    picking.carrier_tracking_ref = tracking_number

        return bool(result)

    def try_get_odoo_tax(self, external_tax_ids):
        """Hook for mapping external tax IDs to Odoo account.tax records."""
        del external_tax_ids
        return False

    def get_taxes_from_external_list(self, product, external_tax_ids):
        """Resolve Odoo account.tax for product given external tax IDs."""
        self.ensure_one()
        del product
        if self.channel == 'shopee':
            if not external_tax_ids and self.shopee_sale_tax_id:
                if not self.shopee_sale_tax_id.company_id or self.shopee_sale_tax_id.company_id == self.company_id:
                    return self.shopee_sale_tax_id
            if external_tax_ids:
                odoo_tax = self.try_get_odoo_tax(external_tax_ids)
                if odoo_tax:
                    return odoo_tax
            return self.env['account.tax']
        if external_tax_ids:
            odoo_tax = self.try_get_odoo_tax(external_tax_ids)
            if odoo_tax:
                return odoo_tax
        return self.env['account.tax']

    def _omni_line_taxes(self, line: dict, data: dict, product=None):
        """Shopee line taxes resolution hook: uses shopee_sale_tax_id if no external taxes."""
        self.ensure_one()
        if self.channel == 'shopee':
            if product is None:
                product = self._omni_get_line_product(line)
            external_tax_ids = line.get('taxes') or []
            if self.shopee_multi_tax:
                return self._shopee_resolve_line_tax(product, external_tax_ids, self._shopee_tax_date())[0]
            return self.get_taxes_from_external_list(product, external_tax_ids)
        return super()._omni_line_taxes(line, data, product=product)

    def _omni_discount_taxes(self, disc: dict, data: dict):
        """Shopee discount taxes hook: uses shopee_sale_tax_id (same company) when set."""
        self.ensure_one()
        if self.channel == 'shopee':
            external_tax_ids = disc.get('taxes') or []
            return self.get_taxes_from_external_list(self.discount_product_id, external_tax_ids)
        return super()._omni_discount_taxes(disc, data)

    def _omni_post_create_order(self, order, data: dict) -> None:
        """Post order creation hook: sync FBS tracking when created in SHIPPED or COMPLETED."""
        super()._omni_post_create_order(order, data)
        if self.channel != 'shopee':
            return
        states = data.get('order_workflow_states') or []
        status = data.get('status') or data.get('order_status') or (states[0] if states else False)
        fulfillment_type = data.get('shopee_fulfillment_type') or order.omni_shopee_fulfillment_type
        if fulfillment_type == 'fbs' and status in ('SHIPPED', 'COMPLETED'):
            order._shopee_sync_fbs_tracking()

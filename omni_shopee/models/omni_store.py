# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member
# pylint: disable=too-many-return-statements,except-pass,no-name-in-module
"""Shopee channel extension on omni.store."""

from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from markupsafe import Markup
import psycopg2.errors
import requests

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from .. import const
from ..exceptions import ShopeeTokenBusy, format_safe_error, is_transient_error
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
                # sudo: read legacy credential fields across ACLs to block direct edits when channel account exists.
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
        candidates = []
        for store in self:
            if store.channel != 'shopee' or store.state != 'active' or not store.shopee_shop_id:
                continue
            try:
                shop_identifier = int(store.shopee_shop_id)
            except ValueError:
                # The standard connector uses an Integer identifier, so a
                # non-numeric value cannot refer to one of its shops.
                continue
            candidates.append((shop_identifier, store.shopee_shop_id))
        if not candidates:
            return

        # sudo: check ownership across companies, reading only the public shop identifier.
        matches = self.env['shopee.shop'].sudo().search_read([
            ('shop_identifier', 'in', [identifier for identifier, _ in candidates]), ('active', '=', True),
        ], fields=['shop_identifier'])
        conflicts = {row['shop_identifier'] for row in matches}
        for identifier, shop_id in candidates:
            if identifier in conflicts:
                raise UserError(self.env._(
                    'Cannot activate Shopee synchronization: shop %(shop_id)s is already synchronized '
                    'by sale_shopee. Archive the shop in sale_shopee before activating omni_shopee.',
                    shop_id=shop_id,
                ))

    @api.private
    def _shopee_ensure_token(self):
        """Ensure an omni.shopee.token row exists for this store."""
        self.ensure_one()
        self.check_access('read')
        # sudo: omni.shopee.token is private (no user ACL); look up/create token after store read check.
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.id)], limit=1)
        if not token:
            # sudo: omni.shopee.token is private (no user ACL); create empty token row for this store.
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
        # sudo: read channel_account credentials after verifying caller read access on the store.
        store = self.sudo()
        # sudo: omni.shopee.token is private (no user ACL); read store OAuth token after store read check.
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
            # sudo: check cross-company/archived stores for duplicate shop_id across record rules.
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
                    raise RetryableJobError(format_safe_error(ex)) from ex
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
                # sudo: omni.shopee.token is private (no user ACL); refresh token in dedicated cursor.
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
        """Return True if this store already built the order and its status is unchanged."""
        self.ensure_one()
        existing = self.env['omni.input.record'].search([
            ('store_id', '=', self.id),
            ('name', '=', str(order_sn)),
            ('order_id', '!=', False),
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
            existing._omni_write_channel_data({'raw_data': new_data})
            return existing

        update_time = (new_data or {}).get('update_time')
        if self.env.context.get('shopee_inline_status_update'):
            self._shopee_apply_polled_status(existing, new_status, update_time, new_data)
            return existing
        formatted_dt = self._shopee_format_status_time(update_time)
        update_key = fields.Datetime.to_string(formatted_dt) if formatted_dt else 'none'
        self.with_delay(
            identity_key=f'shopee_poll_status:{self.id}:{existing.name}:{new_status}:{update_key}',
            channel='root.shopee',
            description=f'Shopee: Status {new_status} for {existing.name}',
        )._shopee_process_order_status_webhook(
            existing.name, new_status, update_time=update_time,
            allow_detail_fallback=False, from_polling=True,
        )
        return existing

    def _shopee_apply_polled_status(self, existing, new_status, update_time, new_data=None):
        """Apply a polled status, persisting only accepted status metadata under the order lock."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                order = existing.order_id
                dt = self._shopee_format_status_time(update_time)
                status_ok, accepted = self.with_context(
                    shopee_return_status_accepted=True,
                )._shopee_process_order_status_webhook(
                    existing.name, new_status, update_time=update_time, allow_detail_fallback=False,
                )
                # Also sync raw_data if the order already matches this exact (status, time) without error
                # (e.g. webhook applied it before polling ran), while never overwriting with stale data.
                matches_current = (
                    status_ok
                    and not order.omni_state_error
                    and order.omni_status_code == new_status
                    and order.omni_status_time == dt
                )
                if status_ok and (accepted or matches_current):
                    if new_data is not None:
                        existing._omni_write_channel_data({'raw_data': new_data})
                    else:
                        minimal_data = existing._to_dict().copy()
                        minimal_data['order_status'] = new_status
                        if update_time is not None:
                            minimal_data['update_time'] = update_time
                        existing._omni_write_channel_data({'raw_data': minimal_data})
        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._omni_reraise_if_transient(ex)
            if isinstance(ex, (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable,
                               psycopg2.errors.DeadlockDetected)):
                raise
            _logger.exception(
                'Shopee "%s": polled status %s for order %s could not be applied',
                self.name, new_status, existing.name,
            )
            self._shopee_flag_status_failure(existing, new_status, format_safe_error(ex))
            status_ok = False

        if not status_ok and not self.env['mail.activity'].search_count([
            ('res_model', '=', existing.order_id._name),
            ('res_id', '=', existing.order_id.id),
            ('omni_alert_key', '=', 'shopee_status_update_error'),
        ]):
            err = existing.order_id.omni_state_error or self.env._(
                'Could not apply Shopee status %(status)s', status=new_status,
            )
            self._shopee_flag_status_failure(existing, new_status, err)
        return status_ok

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
            'blocked_invoice_body': Markup(self.env._(
                '⚠️ <b>WARNING FROM SHOPEE:</b> Shopee cancelled order %s, but its customer invoice is already '
                'POSTED. Accounting must check and reverse the invoice!'
            )) % reference,
            'blocked_invoice_note': self.env._(
                'The buyer cancelled order %s on Shopee but its customer invoice is already posted. Check and '
                'reverse the invoice with accounting.',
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

        pickings = order.picking_ids.filtered(lambda p: p.state != 'cancel')
        has_done_picking = any(p.state == 'done' for p in pickings)
        has_posted_invoice = any(inv.state == 'posted' for inv in order.invoice_ids)
        if has_done_picking or has_posted_invoice:
            summary = messages['blocked_summary']
            if has_done_picking and has_posted_invoice:
                invoice_body = messages.get('blocked_invoice_body', messages['blocked_body'])
                invoice_note = messages.get('blocked_invoice_note', messages['blocked_note'])
                body = messages['blocked_body']
                note = messages['blocked_note']
                if invoice_body != messages['blocked_body']:
                    body = Markup('%s<br/>%s') % (body, invoice_body)
                    note = f"{note}\n{invoice_note}"
                result = 'blocked_done'
            elif has_done_picking:
                body = messages['blocked_body']
                note = messages['blocked_note']
                result = 'blocked_done'
            else:
                body = messages.get('blocked_invoice_body', messages['blocked_body'])
                note = messages.get('blocked_invoice_note', messages['blocked_note'])
                result = 'blocked_invoice'
            if not self.env['mail.activity'].search_count([
                ('res_model', '=', order._name),
                ('res_id', '=', order.id),
                ('omni_alert_key', '=', 'shopee_order_cancellation'),
            ]):
                order.message_post(
                    body=body,
                    message_type='notification',
                    subtype_xmlid='mail.mt_comment',
                )
                self.env['mail.activity'].create({
                    'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id,
                    'note': note,
                    'res_id': order.id,
                    'res_model_id': self.env['ir.model']._get_id(order._name),
                    'user_id': order.user_id.id or self.env.uid,
                    'summary': summary,
                    'omni_alert_key': 'shopee_order_cancellation',
                })
            return result

        pickings.action_cancel()
        if order.locked:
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
            # sudo: omni.shopee.token is private (no user ACL); clear OAuth tokens on authorization reset.
            tokens = self.env['omni.shopee.token'].sudo().search([('store_id', 'in', stores.ids)])
            tokens.write(dict.fromkeys(('access_token', 'refresh_token', 'token_expire_datetime'), False))
            stores.write({'shopee_auth_expire_datetime': False})
        return result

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

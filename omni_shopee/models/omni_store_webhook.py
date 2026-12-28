# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,no-name-in-module,protected-access,too-many-return-statements
"""Shopee webhook dispatch, order-status handling, and tracking sync on omni.store."""

import hashlib
import json
import logging
from markupsafe import Markup
import requests

from odoo import SUPERUSER_ID, api, models
from odoo.exceptions import UserError
from odoo.tools import SQL
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from .. import const
from ..exceptions import ShopeeAPIError, ShopeeResponseFormatError

# Keep the original logger name so existing log assertions and mute_logger decorators match unchanged.
_logger = logging.getLogger('odoo.addons.omni_shopee.models.omni_store')


class OmniStore(models.Model):
    """Shopee webhook handlers, order status updates, and tracking export on omni.store."""

    _inherit = 'omni.store'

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
        # sudo: read web.base.url system parameter (admin-only ir.config_parameter).
        base_url = self.env['ir.config_parameter'].sudo().get_str('web.base.url') or self.get_base_url() or ''
        return base_url.rstrip('/')

    def _shopee_webhook_handlers(self):
        """{push_code: (topic, label, method_name)}. Extend with super() to support more codes."""
        return {
            3: ('order_status_update', 'Order Status Update', '_shopee_process_order_status_webhook'),
            4: ('order_tracking_no', 'Order Tracking No', '_shopee_process_tracking_webhook'),
        }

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
        digest_payload = payload_data
        if code == 29 and isinstance(payload_data.get('updated_values'), list):
            digest_payload = {
                **payload_data,
                'updated_values': sorted(
                    payload_data['updated_values'],
                    key=lambda item: json.dumps(item, sort_keys=True, default=str),
                ),
            }
        digest = hashlib.sha1(json.dumps(digest_payload, sort_keys=True, default=str).encode()).hexdigest()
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

    def _shopee_find_status_order(self, ordersn):
        """Find the sale.order linked to a Shopee order_sn."""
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
            order = input_rec.order_id if input_rec else self.env['sale.order']
        return order

    def _shopee_process_order_status_webhook(
        self, ordersn, status, update_time=None, *, allow_detail_fallback=True, from_polling=False,
    ):
        """Process incoming order status webhook (or queued polled status) notification from Shopee."""
        self.ensure_one()
        return_accepted = bool(self.env.context.get('shopee_return_status_accepted'))
        empty = (False, False) if return_accepted else False
        if not ordersn or not status:
            return empty
        if from_polling:
            existing = self.env['omni.input.record'].search([
                ('store_id', '=', self.id),
                ('name', '=', str(ordersn)),
            ], limit=1)
            if not existing or not existing.order_id:
                return empty
            return self._shopee_apply_polled_status(existing, status, update_time)

        order = self._shopee_find_status_order(ordersn)
        if not order:
            if self.is_order_import_enabled and self._omni_is_importable_status(status):
                # Preserve webhook acknowledgement regardless of the import eligibility outcome.
                self._omni_import_order_if_eligible(ordersn, status, None)
            return empty

        if not order.omni_store_id:
            order.omni_store_id = self.id
        if not order.omni_external_ref:
            order.omni_external_ref = ordersn
        dt = self._shopee_format_status_time(update_time)
        if allow_detail_fallback and not dt and order.omni_status_time:
            status, dt = self._shopee_resolve_untimed_status(order, ordersn)
            if not dt:
                return empty
        order_ctx = order.with_context(omni_external_ref=ordersn)
        if return_accepted:
            return order_ctx._omni_set_status_result(status, dt)
        return order_ctx._omni_set_status(status, dt)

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

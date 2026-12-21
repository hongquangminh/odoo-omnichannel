# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,too-many-return-statements
# pylint: disable=import-error,no-name-in-module
"""Shopee return webhook dispatch, origin wait/hold, and pending-return replay."""
import logging

from odoo import fields, models
from odoo.exceptions import AccessError

from odoo.addons.omni_shopee.const import SHOPEE_RETURN_CREATABLE_STATUSES
from odoo.addons.omni_shopee.exceptions import ShopeeResponseFormatError, raise_transient_error

from .omni_store_return import SHOPEE_RETURN_ORIGIN_MAX_WAITS, SHOPEE_RETURN_ORIGIN_WAIT_SECONDS

# Keep the original logger name so existing log assertions and mute_logger decorators match unchanged.
_logger = logging.getLogger('odoo.addons.omni_shopee_return.models.omni_store_return')


class OmniStore(models.Model):
    """Shopee return webhook handlers and replay flow on omni.store."""

    _inherit = 'omni.store'

    def _shopee_webhook_handlers(self):
        handlers = super()._shopee_webhook_handlers()
        handlers[29] = ('return_updates', 'Return Updates', '_shopee_process_return')
        return handlers

    def _shopee_webhook_job_kwargs(self, code, payload):
        if code == 29:
            return {'return_sn': payload.get('return_sn')}
        return super()._shopee_webhook_job_kwargs(code, payload)

    def _shopee_return_cron_store(self):
        cron_ref = 'omni_shopee_return.ir_cron_shopee_sync_returns'
        cron = self.env.ref(cron_ref, raise_if_not_found=False)
        # The public webhook needs elevated access only to read the scheduled action's user.
        user = cron.sudo().user_id if cron else False
        if not user:
            _logger.error('Shopee return webhook deferred: assign a regular user_id to %s.', cron_ref)
            return self.browse()
        store = self.with_user(user)
        return store if store._omni_cron_user_is_safe(cron_ref) else self.browse()

    def _shopee_webhook_job_store(self, _code):
        if _code != 29:
            return super()._shopee_webhook_job_store(_code)
        return self._shopee_return_cron_store()

    def _shopee_webhook_topic_muted(self, code):
        self.ensure_one()
        return (code == 29 and not self.shopee_webhook_return) or super()._shopee_webhook_topic_muted(code)

    def _shopee_dispatch_webhook_event(self, code, payload_data):
        self.ensure_one()
        if super()._shopee_dispatch_webhook_event(code, payload_data) is False:
            # No status job was queued, so the reconcile job must wait for the same retry.
            return False
        if self.is_active and str(code) == '3' and isinstance(payload_data, dict) \
                and payload_data.get('status') == 'TO_RETURN':
            return_store = self._shopee_return_cron_store()
            if not return_store:
                return False
            identity_key = f'shopee_return_sync:{self.id}'
            if self.env.context.get('shopee_webhook_inbox'):
                identity_key = f"shopee_return_recon:{self.id}:{payload_data.get('ordersn') or ''}"
            return_store.with_company(self.company_id).with_delay(
                identity_key=identity_key,
                description=f'{self.name}: Shopee Return reconcile (TO_RETURN)',
                channel='root.shopee',
            )._shopee_sync_returns(hours_back=2)
        return True

    def _shopee_wait_for_return_origin(self, return_sn, ordersn, origin_wait):
        """Re-check the return later, in a new job, once the origin order import has run."""
        if origin_wait >= SHOPEE_RETURN_ORIGIN_MAX_WAITS or self.env['omni.shopee.order.skipped'].search_count([
            ('store_id', '=', self.id), ('order_sn', '=', ordersn), ('state', '=', 'import_requested')
        ]):
            # Remember only eligible requested origins or exhausted waits, on the accounting-only model.
            self.env['omni.shopee.order.skipped.return'].sudo()._shopee_remember(self, ordersn, return_sn)
        if origin_wait >= SHOPEE_RETURN_ORIGIN_MAX_WAITS:
            _logger.warning(
                "Shopee return %s: origin order %s still missing after %s checks, "
                "waiting for the next reconcile run",
                return_sn, ordersn, origin_wait,
            )
            return
        self.with_company(self.company_id).with_delay(
            eta=SHOPEE_RETURN_ORIGIN_WAIT_SECONDS,
            identity_key=f'shopee_return_wait:{self.id}:{return_sn}',
            description=f'{self.name}: Shopee Process Return {return_sn} (waiting for origin {ordersn})',
            channel='root.shopee',
        )._shopee_process_return(return_sn=return_sn, origin_wait=origin_wait + 1)

    def _shopee_hold_return_for_skipped_origin(self, return_sn, ordersn):
        """Spec 4c: the return of an order the ship cut-off skipped is remembered, and not chased while that
        order belongs to the legacy system or waits for accounting. Returns True when processing must stop."""
        # Read the skipped-origin decision without granting operational users accounting permissions.
        skipped = self.env['omni.shopee.order.skipped'].sudo().search([
            ('store_id', '=', self.id), ('order_sn', '=', ordersn)], limit=1)
        if not skipped or skipped.state == 'import_requested':
            return False
        # Persist the pending return without elevating the store or its jobs.
        self.env['omni.shopee.order.skipped.return'].sudo()._shopee_remember(self, ordersn, return_sn)
        _logger.info("Shopee return %s: origin order %s was skipped at go-live (%s), kept for the "
                     "pre-go-live return report", return_sn, ordersn, skipped.state)
        return True

    def _omni_post_create_order(self, order, data):
        result = super()._omni_post_create_order(order, data)
        if self.channel == 'shopee' and order:
            order_sn = data.get('id') or data.get('ref')
            if order_sn:
                # Pending-return lookup is elevated; the queued store retains the caller's permissions.
                self.env['omni.shopee.order.skipped.return'].sudo()._shopee_enqueue_replay(self, order_sn)
        return result

    def _shopee_replay_pending_return(self, pending_id):
        """Replay a remembered return once its origin exists and write the explicit outcome on the row.
        An empty answer from Shopee is transient: the job retries and, after the last try, ends failed in the job
        list while the row stays 'pending'."""
        self.ensure_one()
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        # Replay may read/write the accounting-only row, limited to this store.
        pending = self.env['omni.shopee.order.skipped.return'].sudo().browse(pending_id).exists()
        if not pending or pending.processed_at:
            return False
        if pending.store_id.id != self.id:
            raise AccessError(self.env._('The return request does not belong to this store.'))
        detail = self.adapter.get_return_detail(pending.return_sn)
        if not detail:
            raise_transient_error(self.env, self.env._(
                'Shopee has not returned details for return request %s; try again later.', pending.return_sn),
                seconds=600)
        if detail['order_sn'].strip() != pending.order_sn:
            raise ShopeeResponseFormatError('get_return_detail', 'order_sn')
        # one fetch: the processing and the outcome below read the same answer
        # A pending-return replay must not elevate the ordinary origin-import pipeline.
        if detail.get('status') == 'CANCELLED' or self.env['sale.order']._omni_from_external(
                self, pending.order_sn, raise_error=False):
            self._shopee_process_return(return_sn=pending.return_sn, detail=detail)
        result, reason, return_order = self._shopee_replay_outcome(pending, detail)
        pending.write({
            'replay_result': result,
            'replay_reason': reason,
            'return_order_id': return_order.id,
            'processed_at': fields.Datetime.now() if result in ('done', 'closed') else False,
        })
        return result

    def _shopee_replay_outcome(self, pending, detail):
        """(result, reason, return order) after a replay (spec rev.9.2, 4c). Only 'done' (confirmed return order)
        and 'closed' (request cancelled, nothing left in Odoo) end it; every other case stays 'pending'."""
        # sudo: outcome lookup of the pending return in this company; operational users lack ACL.
        return_order = self.env['sale.order'].sudo().search([
            ('omni_shopee_return_sn', '=', pending.return_sn), ('company_id', '=', self.company_id.id)], limit=1)
        status = detail.get('status')
        if status == 'CANCELLED':
            if not return_order:
                return 'closed', self.env._(
                    'Shopee cancelled the return request; no return order exists, so no action is '
                    'needed.'), return_order
            if return_order.state == 'cancel':
                return 'closed', self.env._(
                    'Shopee cancelled the return request; return order %s is cancelled.',
                    return_order.name), return_order
            return 'pending', self.env._(
                'Shopee cancelled the return request but return order %s could not be cancelled; see activities '
                'on the order.', return_order.name), return_order
        if status not in SHOPEE_RETURN_CREATABLE_STATUSES:
            return 'pending', self.env._(
                'Return request status "%s" is not supported yet; click "Reprocess" after Shopee updates it.',
                status or self.env._('empty')), return_order
        origin = self.env['sale.order']._omni_from_external(self, pending.order_sn, raise_error=False)
        if not origin:
            return 'pending', self.env._('Original order %s is not yet in Odoo.', pending.order_sn), return_order
        if origin.state == 'cancel':
            return 'pending', self.env._(
                'Original order %s is cancelled in Odoo; an accountant must review the return request.',
                origin.name), return_order
        if not return_order:
            return 'pending', self.env._(
                'Cannot create the return order: no request items match original order %s; see activities on the '
                'original order.', origin.name), return_order
        if return_order.state in ('sale', 'done'):
            return 'done', self.env._('Return order %s is confirmed.', return_order.name), return_order
        todo = ', '.join(return_order.activity_ids.mapped('summary')) or self.env._('confirm the return order')
        return 'pending', self.env._(
            'Return order %(order)s is still in draft; action needed: %(todo)s',
            order=return_order.name, todo=todo), return_order

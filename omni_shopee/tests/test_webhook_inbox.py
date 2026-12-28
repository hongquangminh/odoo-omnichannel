# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Durable Shopee webhook reception and dispatch."""

import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests.common import HttpCase

from ..models.omni_shopee_webhook_inbox import _event_key, canonical_payload
from ..shopee_api import ShopeeAPIClient


class TestShopeeWebhookInbox(HttpCase):
    """Confirm signing, duplicate acknowledgement and delayed dispatch over HTTP."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch('odoo.addons.omni_shopee.controllers.webhook._APP_RATE_WINDOWS', {}))
        self.store = self.env['omni.store'].create({
            'name': 'Inbox fixture store', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '990101005', 'shopee_push_partner_key': 'synthetic-inbox-key',
        })
        self.params = self.env['ir.config_parameter'].sudo()
        self.params.set_bool('omni_shopee.inbox_enabled', True)

    def _push(self, data, signed=True, code=3):
        path = '/omni/shopee/webhook'
        body = json.dumps({'shop_id': self.store.shopee_shop_id, 'code': code, 'data': data}).encode()
        signing_input = f'{self.base_url()}{path}|'.encode() + body
        signature = hmac.new(b'synthetic-inbox-key', signing_input, hashlib.sha256).hexdigest()
        return self.url_open(path, data=body, headers={
            'Authorization': signature if signed else '0' * 64, 'Content-Type': 'application/json',
        })

    def test_signed_push_waits_in_inbox_and_dispatches_once(self):
        """A repeated HTTP event survives beyond the lifetime of its queue job."""
        payload = {'ordersn': 'INBOX-SYN-01', 'status': 'READY_TO_SHIP', 'update_time': 1780000000}
        with patch.object(type(self.store), '_shopee_dispatch_webhook_event') as dispatch:
            self.assertEqual(self._push(payload, signed=False).status_code, 401)
            self.assertEqual(self._push(payload).status_code, 200)
            self.assertEqual(self._push(dict(payload, noise='different')).status_code, 200)
            dispatch.assert_not_called()
            inbox = self.env['omni.shopee.webhook.inbox'].sudo()
            event = inbox.search([('store_id', '=', self.store.id)])
            self.assertEqual(len(event), 1)
            self.assertEqual(event.state, 'pending')
            # pylint: disable-next=protected-access
            inbox._dispatch_batch()
            self.assertEqual(event.state, 'done')
            self.assertFalse(event.payload)
            self.assertEqual(self._push(payload).status_code, 200)
            self.assertEqual(inbox.search_count([('store_id', '=', self.store.id)]), 1)
            dispatch.assert_called_once()

    def test_backpressure_does_not_drop_or_reject_a_duplicate(self):
        """Once saturated, an acknowledged event remains a success on every retry."""
        self.params.set_int('omni_shopee.inbox_pending_hard_limit', 1)
        data = {'ordersn': 'INBOX-SYN-02', 'status': 'READY_TO_SHIP', 'update_time': 1780000001}
        self.assertEqual(self._push(data).status_code, 200)
        rejected = self._push(dict(data, ordersn='INBOX-SYN-03'))
        self.assertEqual(rejected.status_code, 503)
        self.assertEqual(rejected.headers['Retry-After'], '300')
        self.assertEqual(self._push(data).status_code, 200)

    def test_code_29_uses_canonical_hash_and_authorization_is_required(self):
        """The temporary return key distinguishes different nested changes."""
        base = {'return_sn': 'INBOX-RET', 'updated_values': [{'update_field': 'return_status', 'new_value': 'CLOSED'}]}
        reordered = {'updated_values': [{'new_value': 'CLOSED', 'update_field': 'return_status'}],
                     'return_sn': 'INBOX-RET'}
        other = dict(base, updated_values=[{'update_field': 'logistics_status', 'new_value': 'IN_TRANSIT'}])

        event_key = _event_key(29, base, canonical_payload(base))
        self.assertEqual(event_key, _event_key(29, reordered, canonical_payload(reordered)))
        self.assertNotEqual(event_key, _event_key(29, other, canonical_payload(other)))
        multi = {'return_sn': 'INBOX-RET', 'updated_values': [
            {'update_field': 'return_status', 'new_value': 'CLOSED'},
            {'update_field': 'logistics_status', 'new_value': 'IN_TRANSIT'},
        ]}
        multi_reversed = dict(multi, updated_values=list(reversed(multi['updated_values'])))
        multi_changed = dict(multi, updated_values=[
            {'update_field': 'return_status', 'new_value': 'CLOSED'},
            {'update_field': 'logistics_status', 'new_value': 'DELIVERED'},
        ])
        self.assertEqual(
            _event_key(29, multi, canonical_payload(multi)),
            _event_key(29, multi_reversed, canonical_payload(multi_reversed)),
        )
        self.assertNotEqual(
            _event_key(29, multi, canonical_payload(multi)),
            _event_key(29, multi_changed, canonical_payload(multi_changed)),
        )
        self.assertEqual(self._push(multi_reversed, code=29).status_code, 200)
        self.assertEqual(self._push(multi, code=29).status_code, 200)
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        self.assertEqual(inbox.search_count([('store_id', '=', self.store.id)]), 1)
        handler = ('return_update', 'Return Update', '_shopee_process_return_webhook')
        self.params.set_bool('omni_shopee.inbox_enabled', False)
        with patch.object(type(self.store), '_shopee_webhook_handlers', return_value={29: handler}), \
                patch.object(type(self.store), '_shopee_webhook_topic_muted', return_value=False), \
                patch.object(type(self.store), '_shopee_webhook_job_store') as job_store:
            self.assertEqual(self._push(multi, code=29).status_code, 200)
            self.assertEqual(self._push(multi_reversed, code=29).status_code, 200)
            with_delay = job_store.return_value.with_company.return_value.with_delay
            identities = [call.kwargs['identity_key'] for call in with_delay.call_args_list]
        self.assertEqual(len(identities), 2)
        self.assertEqual(identities[0], identities[1])
        with self.assertRaises(AccessError):
            self.env['omni.shopee.webhook.inbox'].with_user(self.env.ref('base.public_user')).search([])

    def test_savepoint_rolls_back_a_partial_dispatch_only(self):
        """One job creation rolls back without losing the other acknowledged event."""
        payload = {'ordersn': 'INBOX-RETRY-01', 'status': 'READY_TO_SHIP', 'update_time': 1780000002}
        for selected in (payload, dict(payload, ordersn='INBOX-RETRY-02')):
            self.assertEqual(self._push(selected).status_code, 200)
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        events = inbox.search([('store_id', '=', self.store.id)], order='id')
        # pylint: disable-next=protected-access
        dispatch_event = type(inbox)._dispatch_event

        def fail_after_dispatch(event):
            dispatch_event(event)
            if event == events[0]:
                raise RuntimeError('Synthetic crash before commit')

        with patch.object(type(inbox), '_dispatch_event', fail_after_dispatch):
            # pylint: disable-next=protected-access
            self.assertEqual(inbox._dispatch_batch(), 2)

        self.assertEqual(events[0].state, 'pending')
        self.assertEqual(events[0].attempts, 1)
        self.assertEqual(events[0].payload, payload)
        self.assertEqual(events[1].state, 'done')
        self.assertFalse(events[1].payload)
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_process_order_status_webhook')])
        self.assertEqual(len(jobs), 1)
        self.assertIn('INBOX-RETRY-02', str(jobs.kwargs))

    def test_inbox_tracking_fetches_current_package_when_event_arrives_late(self):
        """Untimed tracking pushes cannot revert tracking for the same package."""
        partner = self.env['res.partner'].create({'name': 'Synthetic inbox tracking buyer'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.store.company_id.id,
            'omni_store_id': self.store.id,
            'omni_external_ref': 'INBOX-SYN-ORDER',
        })

        def fetch_current(*_args, **kwargs):
            if fetch.call_count == 1:
                self.env.cr.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid()
                        AND locktype = 'relation' AND relation = 'sale_order'::regclass
                        AND mode = 'RowShareLock' AND granted
                    )
                """)
                self.assertFalse(self.env.cr.fetchone()[0])
            self.assertEqual(kwargs['timeout'], 5)
            return {'tracking_number': 'INBOX-SYN-CURRENT'}

        with patch.object(ShopeeAPIClient, 'get_tracking_number', side_effect=fetch_current) as fetch:
            for tracking in ('INBOX-SYN-CURRENT', 'INBOX-SYN-STALE', 'INBOX-SYN-STALE'):
                # pylint: disable-next=protected-access
                self.store._shopee_process_tracking_webhook(
                    'INBOX-SYN-ORDER', tracking, package_number='INBOX-SYN-PACKAGE', refresh_tracking=True,
                )
                self.assertEqual(order.omni_shopee_tracking_ref, 'INBOX-SYN-CURRENT')
        self.assertEqual(fetch.call_count, 3)
        fetch.assert_called_with('INBOX-SYN-ORDER', package_number='INBOX-SYN-PACKAGE', timeout=5)

    def test_growing_backlog_wakes_cron_again(self):
        """An insert racing the end of a cron run cannot strand the backlog."""
        self.params.set_int('omni_shopee.inbox_batch_size', 2)
        cron = self.env.ref('omni_shopee.ir_cron_shopee_webhook_inbox')
        with patch.object(type(cron), '_trigger') as wake:
            for index, expected in enumerate((1, 1, 2)):
                payload = {'ordersn': f'SYN-INBOX-WAKE-{index}', 'status': 'READY_TO_SHIP'}
                self.assertEqual(self._push(payload).status_code, 200)
                self.assertEqual(wake.call_count, expected)

    def test_rollback_flag_keeps_pending_event_dispatchable(self):
        """Turning the flag off restores the legacy route while the inbox drains."""
        payload = {'ordersn': 'SYN-INBOX-DRAIN', 'status': 'READY_TO_SHIP'}
        domain = [('store_id', '=', self.store.id)]
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        jobs = self.env['queue.job']
        before = jobs.search_count([('method_name', '=', '_shopee_process_order_status_webhook')])
        self.assertEqual(self._push(payload).status_code, 200)
        event = inbox.search(domain)
        self.assertEqual(event.state, 'pending')
        self.params.set_bool('omni_shopee.inbox_enabled', False)
        self.assertEqual(self._push(dict(payload, ordersn='SYN-INBOX-LEGACY')).status_code, 200)
        self.assertEqual(inbox.search(domain), event)
        self.assertEqual(jobs.search_count([('method_name', '=', '_shopee_process_order_status_webhook')]), before + 1)
        # pylint: disable-next=protected-access
        self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual(event.state, 'done')
        self.assertEqual(jobs.search_count([('method_name', '=', '_shopee_process_order_status_webhook')]), before + 2)

    def test_deferred_dispatch_keeps_acknowledged_event_until_job_is_queued(self):
        """A store or topic switched off after the 200 cannot consume the event without queuing a job."""
        payload = {'ordersn': 'SYN-INBOX-DEFER', 'status': 'READY_TO_SHIP', 'update_time': 1780000010}
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        method = '_shopee_process_order_status_webhook'
        jobs = self.env['queue.job']
        before = jobs.search_count([('method_name', '=', method)])
        self.assertEqual(self._push(payload).status_code, 200)
        event = inbox.search([('store_id', '=', self.store.id)])
        for disable, enable in (
            ({'shopee_webhook_order_status': False}, {'shopee_webhook_order_status': True}),
            ({'state': 'inactive'}, {'state': 'active'}),
        ):
            self.store.write(disable)
            # pylint: disable-next=protected-access
            self.assertEqual(inbox._dispatch_batch(), 1)
            self.assertEqual(event.state, 'pending')
            self.assertEqual(event.payload, payload)
            self.assertEqual(event.attempts, 0)
            self.assertGreater(event.next_attempt_at, fields.Datetime.now())
            self.assertEqual(jobs.search_count([('method_name', '=', method)]), before)
            # A retry of the same event is still acknowledged without creating a second row.
            self.assertEqual(self._push(payload).status_code, 200)
            self.assertEqual(inbox.search_count([('store_id', '=', self.store.id)]), 1)
            self.store.write(enable)
            event.next_attempt_at = fields.Datetime.now()
        # pylint: disable-next=protected-access
        self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual(event.state, 'done')
        self.assertFalse(event.payload)
        self.assertEqual(jobs.search_count([('method_name', '=', method)]), before + 1)

    def test_retention_uses_done_time_and_keeps_pending_and_failed(self):
        """Receipt age alone cannot purge a record or its idempotency key."""
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        now = fields.Datetime.now()
        received = now - timedelta(days=10)
        common = {'store_id': self.store.id, 'code': 3, 'received_at': received}
        expired, recent, pending, failed = inbox.create([
            dict(common, event_key='SYN-EXPIRED', state='done', done_at=received),
            dict(common, event_key='SYN-RECENT', state='done', done_at=now),
            dict(common, event_key='SYN-PENDING', state='pending', payload={'ordersn': 'SYN-PENDING'}),
            dict(common, event_key='SYN-FAILED', state='failed', payload={'ordersn': 'SYN-FAILED'}),
        ])
        with patch.object(type(self.env['ir.cron']), '_commit_progress'):
            # pylint: disable-next=protected-access
            inbox._cron_cleanup()
        self.assertFalse(expired.exists())
        self.assertEqual((recent | pending | failed).exists(), recent | pending | failed)
        self.assertTrue(pending.payload)
        self.assertTrue(failed.payload)

    def test_push_does_not_require_a_global_admission_record(self):
        """A valid push below the soft cap is accepted without a shared gate."""
        payload = {'ordersn': 'SYN-INBOX-LOCK', 'status': 'READY_TO_SHIP'}
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        domain = [('store_id', '=', self.store.id)]
        gate = self.env.ref('omni_shopee.webhook_inbox_admission', raise_if_not_found=False)
        if gate:
            gate.unlink()
        self.assertEqual(self._push(payload).status_code, 200)
        self.assertEqual(inbox.search_count(domain), 1)

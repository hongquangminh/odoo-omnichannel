# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Deletion and targeted recovery of Shopee escrow releases."""
from datetime import datetime
from unittest.mock import call, patch

import requests
from freezegun import freeze_time

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user

from odoo.addons.omni_shopee.exceptions import (  # pylint: disable=import-error,no-name-in-module
    ShopeeAPIError, ShopeeResponseFormatError,
)
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient  # pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from .common import RELEASE_TS, ShopeePaymentCase

SN = 'SYN-ORDER-16'
RELEASE = datetime(2026, 10, 2, 4, 42, 11)
LIST_API = 'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_escrow_list'
REQUEST_ONCE = ShopeeAPIClient._shopee_request_once  # pylint: disable=protected-access
DETAILS_API = 'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient._fetch_order_details'
# Shop midnight on 2026-09-01, expressed in UTC, and the same instant as Shopee epoch seconds.
CUTOFF = datetime(2026, 8, 31, 17, 0, 0)
CUTOFF_TS = 1788195600


class TestEscrowDeleteAndRecover(ShopeePaymentCase):
    """Run targeted recovery through the same queued job and accounting flow as discovery."""

    @classmethod
    def setUpClass(cls):
        """Use an ordinary operator with read-only store access."""
        super().setUpClass()
        cls.operator = new_test_user(
            cls.env, login='sp_recovery_operator',
            groups='omni_core.group_omni_user,account.group_account_user,sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])

    def _recover(self):
        return self.shopee_store.with_user(self.operator).action_shopee_recover_escrow(
            '  ' + SN + ' ', '2026-09-15', '2026-10-15')

    def _jobs(self):
        return self.env['queue.job'].search([('identity_key', '=', f'shopee_escrow:{self.shopee_store.id}:{SN}')])

    def _invoice_order(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        order.user_id = self.operator
        return self.invoice(order)

    def test_unsettled_escrow_deletion(self):
        """All readers receive the actionable error, including a caller using sudo."""
        escrow = self.env['omni.shopee.escrow'].create({'store_id': self.shopee_store.id, 'order_sn': SN})
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.settlement_log_ids)
        for user in (self.manager, self.accountant):
            self.assertFalse(escrow.with_user(user).has_access('unlink'))
        for record in (escrow.with_user(self.manager), escrow.with_user(self.accountant), escrow.sudo()):
            with self.assertRaisesRegex(UserError, 'Mark as Handled Manually'):
                record.unlink()
        for user in (self.user_a, self.accountant_b):
            with self.assertRaises(AccessError):
                escrow.with_user(user).unlink()
        with self.assertRaises(AccessError):
            escrow.with_user(self.manager).with_context(module_uninstall=True).unlink()
        self.assertTrue(escrow.exists())
        escrow.with_context(module_uninstall=True).unlink()
        self.assertFalse(escrow.exists())

    def _assert_store_note(self, previous, status, released):
        note = self.shopee_store.message_ids - previous
        self.assertEqual(len(note), 1)
        self.assertEqual(note.subtype_id, self.env.ref('mail.mt_note'))
        self.assertEqual(note.author_id, self.operator.partner_id)
        for value in (self.operator.name, SN, status, str(released or 'Unknown'), '2026-11-01 10:30:00 UTC'):
            self.assertIn(value, note.body)

    def _perform_recovery_job(self):
        queued = self._jobs()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued.method_name, '_shopee_sync_escrow')
        self.assertEqual(queued.channel, 'root.shopee')
        self.assertEqual(queued.name, f'{self.shopee_store.name}: Shopee escrow {SN}')
        job = Job.load(self.env, queued.uuid)
        self.assertEqual(job.recordset.env.uid, self.operator.id)
        self.assertFalse(job.recordset.env.su)
        self.assertEqual(job.kwargs['release_time'], RELEASE)
        with self.mock_shopee(SN):
            job.perform()
        job.set_done()
        job.store()

    def test_module_uninstall_context_does_not_let_a_login_delete(self):
        """RPC may send any context; no logged-in user, Administrator included, can delete with it."""
        escrow = self.env['omni.shopee.escrow'].create({'store_id': self.shopee_store.id, 'order_sn': SN})
        system_admin = new_test_user(
            self.env, login='sp_system_admin', groups='base.group_system,account.group_account_manager',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        administrator = self.env.ref('base.user_admin')
        administrator.company_ids = [Command.link(self.company.id)]
        for user in (self.manager, system_admin, administrator):
            record = escrow.with_user(user).with_context(
                module_uninstall=True, allowed_company_ids=self.company.ids)
            with self.subTest(user=user.login):
                self.assertFalse(record.env.su)
                self.assertTrue(record.has_access('read'))
                with self.assertRaises(AccessError):
                    record.unlink()
                self.assertTrue(escrow.exists())

    def _recover_after_cutover(self, details):
        """List the release, then answer the cutover's order detail read with ``details``."""
        self.shopee_store.orders_cut_off_datetime = CUTOFF
        with patch(LIST_API, return_value=([{'order_sn': SN, 'escrow_release_time': RELEASE_TS}], False)), patch(
                DETAILS_API, **details), freeze_time('2026-11-01 10:30:00'):
            return self._recover()

    def _wizard_notification(self, details):
        """Run the accountant's button and return what the screen shows."""
        wizard = self.env['omni.shopee.escrow.recover.wizard'].with_user(self.operator).create({
            'store_id': self.shopee_store.id, 'order_sn': SN, 'date_from': '2026-10-01', 'date_to': '2026-10-02'})
        with patch(LIST_API, return_value=([{'order_sn': SN, 'escrow_release_time': RELEASE_TS}], False)), patch(
                DETAILS_API, **details):
            return wizard.action_recover()['params']

    def _assert_not_queued(self, details, status, warning):
        previous = self.shopee_store.message_ids
        result = self._recover_after_cutover(details)
        self.assertEqual(result, {'status': status, 'release_time': RELEASE, 'escrow_id': False})
        self._assert_store_note(previous, status, RELEASE)
        params = self._wizard_notification(details)
        self.assertEqual((params['type'], params['sticky']), ('warning', True))
        self.assertIn(warning, params['message'])
        self.assertFalse(self._jobs())
        self.assertFalse(self.escrow(SN))

    def test_recover_before_cutover_is_not_queued(self):
        """An order of the legacy system is reported as excluded, not as queued."""
        details = {'return_value': [{'order_sn': SN, 'create_time': CUTOFF_TS - 1}]}
        self._assert_not_queued(details, 'excluded', 'Settle its escrow in the legacy system')

    def test_recover_unknown_create_time_is_not_queued(self):
        """Without a verifiable creation date the accountant is told to retry, not that it succeeded."""
        self._assert_not_queued({'return_value': []}, 'unverified', 'Try again later')

    def test_recover_after_cutover_is_queued(self):
        """An order created on or after the cut-off is queued as before."""
        result = self._recover_after_cutover({'return_value': [{'order_sn': SN, 'create_time': CUTOFF_TS}]})
        self.assertEqual(result, {'status': 'queued', 'release_time': RELEASE, 'escrow_id': False})
        self.assertEqual(len(self._jobs()), 1)

    def test_recover_cutover_shopee_errors_are_readable(self):
        """A failed cutover read is a UserError without response content, and leaves nothing behind."""
        secret = 'SECRET-RESPONSE-BODY'
        api_error = ShopeeAPIError('get_order_detail', 'error_param', secret, response={'access_token': secret})
        cases = (
            (api_error, r'refused the order detail request \(error_param\)'),
            (ShopeeResponseFormatError('get_order_detail', secret), 'invalid order details'),
        )
        previous = self.shopee_store.message_ids
        for error, message in cases:
            with self.subTest(message), self.assertRaisesRegex(UserError, message) as caught:
                self._recover_after_cutover({'side_effect': error})
            self.assertNotIn(secret, str(caught.exception))
        self.assertFalse(self._jobs())
        self.assertEqual(self.shopee_store.message_ids, previous)

    def test_recover_missing_historical_release(self):
        """A release behind the cursor on the second API slice creates one posted payment."""
        invoice = self._invoice_order()
        state = self.shopee_store._shopee_escrow_sync_state()  # pylint: disable=protected-access
        state.last_release_time = datetime(2026, 10, 30)
        previous = self.shopee_store.message_ids
        self.assertFalse(self.escrow(SN))
        with patch(LIST_API, side_effect=[
            ([{'order_sn': 'ANOTHER', 'escrow_release_time': RELEASE_TS}], False),
            ([{'order_sn': SN, 'escrow_release_time': str(RELEASE_TS)}], False),
        ]) as listing, freeze_time('2026-11-01 10:30:00'):
            result = self._recover()
        # Midnight in the shop is 17:00 UTC on the preceding day. Each API slice spans 14 days.
        self.assertEqual(listing.call_args_list, [
            call(1789405200, 1790614800, page_no=1), call(1790614800, 1791824400, page_no=1)])
        self.assertEqual(result, {'status': 'queued', 'release_time': RELEASE, 'escrow_id': False})
        self._assert_store_note(previous, 'queued', RELEASE)
        self._perform_recovery_job()
        escrow = self.escrow(SN)
        self.assertEqual((escrow.state, escrow.release_time), ('posted', RELEASE), escrow.review_reason)
        self.assertTrue(escrow.payment_id)
        self.assertEqual(escrow.payment_id.move_id.state, 'posted')
        self.assertEqual(invoice.amount_residual, 0)
        self.assertEqual(state.last_release_time, datetime(2026, 10, 30))

    def test_recover_pending_then_settled(self):
        """Fill the pending record in place, then leave all accounting documents intact on replay."""
        self._invoice_order()
        escrow = self.sync(SN, released=False)
        self.assertFalse(escrow.release_time)
        with patch(LIST_API, return_value=([{'order_sn': SN, 'escrow_release_time': RELEASE_TS}], False)):
            result = self._recover()
        self.assertEqual(result, {'status': 'queued', 'release_time': RELEASE, 'escrow_id': escrow.id})
        self._perform_recovery_job()
        self.assertEqual(self.escrow(SN), escrow)
        self.assertEqual((escrow.state, escrow.release_time), ('posted', RELEASE), escrow.review_reason)
        self.assertTrue(escrow.payment_id)
        self.assertEqual(escrow.payment_id.move_id.state, 'posted')
        self._assert_closed_recovery(escrow, 'already_settled')

    def _assert_closed_recovery(self, escrow, status):
        previous = self.shopee_store.message_ids
        jobs = self._jobs()
        payments = self.env['account.payment'].search([])
        moves = self.env['account.move'].search([])
        with patch(LIST_API) as listing, freeze_time('2026-11-01 10:30:00'):
            result = self._recover()
        listing.assert_not_called()
        self.assertEqual(result, {'status': status, 'release_time': escrow.release_time, 'escrow_id': escrow.id})
        self._assert_store_note(previous, status, escrow.release_time)
        self.assertEqual(self._jobs(), jobs)
        self.assertEqual(self.escrow(SN), escrow)
        self.assertEqual(self.env['account.payment'].search([]), payments)
        self.assertEqual(self.env['account.move'].search([]), moves)

    def test_recover_manual_skip(self):
        """Manual handling remains final even when the release time is unknown."""
        escrow = self.sync(SN, released=False)
        escrow.with_user(self.accountant).action_mark_manual('Reconciled outside Odoo')
        self._assert_closed_recovery(escrow, 'manual')
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))

    def test_recover_known_release_via_owner_wizard(self):
        """Use the stored timestamp and prevent another accountant from using this wizard."""
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': SN, 'release_time': RELEASE})
        wizard = self.env['omni.shopee.escrow.recover.wizard'].with_user(self.operator).create({
            'store_id': self.shopee_store.id, 'order_sn': SN, 'date_from': '2026-10-01', 'date_to': '2026-10-02'})
        other = wizard.with_user(self.manager)
        self.assertFalse(other.search([('id', '=', wizard.id)]))
        with self.assertRaises(AccessError):
            other.read(['order_sn'])
        with self.assertRaises(AccessError):
            other.action_recover()
        with patch(LIST_API) as listing:
            self.assertEqual(wizard.action_recover()['tag'], 'display_notification')
            result = self._recover()
        listing.assert_not_called()
        self.assertEqual(result, {'status': 'queued', 'release_time': RELEASE, 'escrow_id': escrow.id})
        self.assertEqual(len(self._jobs()), 1)
        self.assertEqual(Job.load(self.env, self._jobs().uuid).kwargs['release_time'], RELEASE)

    def test_recovery_requires_groups_and_store_access(self):
        """Deny either single-role user and a foreign store before contacting Shopee."""
        with patch(LIST_API) as listing:
            for user in (self.accountant, self.user_a):
                with self.assertRaisesRegex(AccessError, 'Omnichannel and accounting permissions'):
                    self.shopee_store.with_user(user).action_shopee_recover_escrow(SN, '2026-10-01', '2026-10-02')
            with self.assertRaises(AccessError):
                self.foreign_store.with_user(self.operator).action_shopee_recover_escrow(
                    SN, '2026-10-01', '2026-10-02')
        listing.assert_not_called()
        self.assertFalse(self._jobs())

    def test_recovery_input_validation(self):
        """Reject invalid input before listing or enqueueing."""
        with patch(LIST_API) as listing:
            for number, start, end in (('  ', '2026-10-01', '2026-10-02'), (SN, '2026-10-03', '2026-10-02'),
                                       (SN, '2026-10-01', '2026-11-01'), (SN, False, False), (SN, 'bad-date', False)):
                with self.subTest(number=number, start=start, end=end), self.assertRaises(UserError):
                    self.shopee_store.with_user(self.operator).action_shopee_recover_escrow(number, start, end)
            with self.assertRaisesRegex(UserError, 'Shopee store'):
                self.store.with_user(self.operator).action_shopee_recover_escrow(SN, '2026-10-01', '2026-10-02')
        listing.assert_not_called()
        self.assertFalse(self._jobs())

    def test_missing_or_invalid_release(self):
        """Only a matching order with a valid timestamp can start settlement."""
        for items in ([], [{'order_sn': SN, 'escrow_release_time': True}], [{'order_sn': 'OTHER'}]):
            with self.subTest(items=items), patch(LIST_API, return_value=(items, False)), self.assertRaisesRegex(
                    UserError, f'Order {SN} was not found'):
                self._recover()
        self.assertFalse(self._jobs())
        self.assertFalse(self.escrow(SN))

    def test_recovery_shopee_errors_are_readable(self):
        """Shopee failures on the button become a UserError without response content, and queue nothing."""
        secret = 'SECRET-RESPONSE-BODY'
        api_error = ShopeeAPIError('get_escrow_list', 'error_param', secret, response={'access_token': secret})
        cases = (
            ('api', {'side_effect': api_error}, r'refused the escrow list request \(error_param\)'),
            ('format', {'side_effect': ShopeeResponseFormatError('get_escrow_list', secret)}, 'invalid escrow list'),
            ('incomplete', {'return_value': ([], True)}, 'cannot scan them all'),
        )
        previous = self.shopee_store.message_ids
        for name, mock_kwargs, message in cases:
            with self.subTest(name):
                with patch(LIST_API, **mock_kwargs), self.assertRaisesRegex(UserError, message) as caught:
                    self._recover()
                self.assertNotIn(secret, str(caught.exception))
        for name, error in (('timeout', requests.exceptions.Timeout(secret)),
                            ('network', requests.exceptions.ConnectionError(secret))):
            with self.subTest(name):
                # Undo the unmocked-call guard so the real transport maps the network error.
                with patch.object(ShopeeAPIClient, '_shopee_request_once', REQUEST_ONCE), patch(
                        'requests.get', side_effect=error), self.assertRaisesRegex(
                        UserError, 'connection error') as caught:
                    self._recover()
                self.assertNotIn(secret, str(caught.exception))
        self.assertFalse(self._jobs())
        self.assertFalse(self.escrow(SN))
        self.assertEqual(self.shopee_store.message_ids, previous)

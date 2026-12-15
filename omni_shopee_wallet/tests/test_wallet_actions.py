# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-class-docstring,missing-function-docstring,too-many-public-methods,no-member
# pylint: disable=c-extension-no-member
"""Manual wallet actions introduced by Slice 3B Task 7."""

import importlib.util
import time
from pathlib import Path
from unittest.mock import patch

import psycopg2.errors
from lxml import etree

from odoo.fields import Command
from odoo.tests import new_test_user
from odoo.exceptions import AccessError, UserError

from odoo.tools import mute_logger

from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from ..const import (
    ALERT_BREAK, BREAK_ALERT_COUNT, FROZEN_FIELDS, GRANTS_KEY, T_ESCROW_ADD, T_ESCROW_MINUS, T_FSF, T_RR,
)
from .common import WalletSyncCase


class TestZWalletActions(WalletSyncCase):

    def review_tx(self):
        tx = self.make_tx(T_ESCROW_ADD, 100, order_sn='990101ACT00001')
        tx._to_review('no_escrow', 'test')
        return tx

    def suspense_tx(self, order_sn='990101ACTCXL1'):
        tx = self.make_tx('ADS_TOPUP_DEDUCT', -41300, order_sn=order_sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'unknown_type'))
        tx.with_user(self.accountant).action_book_suspense()
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'suspense'))
        return tx

    def test_action_book_suspense(self):
        tx = self.review_tx()
        with self.assertRaises(AccessError):
            tx.with_user(self.billing).action_book_suspense()
        tx.with_user(self.accountant).action_book_suspense()
        lock = self.env['omni.shopee.wallet.order.lock'].search([
            ('store_id', '=', self.shopee_store.id), ('order_sn', '=', tx.order_sn)])
        self.assertEqual((tx.state, tx.suspense, tx.booking_id.kind), ('booked', True, 'suspense'))
        self.assertEqual(lock.suspense_tx_id, tx)
        with self.assertRaises(UserError):
            tx.with_user(self.accountant).action_book_suspense()

    def test_retry_runs_the_handler_again(self):
        sn = self.escrow_alias(267123)
        tx = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        tx._to_review('no_escrow', 'test')
        self.settle_escrow(sn)
        with self.assertRaises(AccessError):
            tx.with_user(self.billing).action_retry()
        tx.with_user(self.accountant).action_retry()
        self.assertEqual(tx.state, 'matched')

    def test_bulk_retry_handles_business_errors_per_record(self):
        sn_first = self.escrow_alias(267123)
        sn_second = self.escrow_alias(84333)
        first = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn_first)
        first._to_review('no_escrow', 'test')
        failing = self.make_tx(T_ESCROW_ADD, 1, order_sn='990101BULKFAIL')
        failing._to_review('config', 'test')
        second = self.make_tx(T_ESCROW_ADD, 84333, order_sn=sn_second)
        second._to_review('no_escrow', 'test')
        self.settle_escrow(sn_first)
        self.settle_escrow(sn_second)
        tx_model = type(self.Tx)
        original = tx_model._dispatch

        def dispatch(tx):
            if tx.id == failing.id:
                raise UserError(self.env._('Broken configuration.'))
            return original(tx)

        with patch.object(tx_model, '_dispatch', autospec=True, side_effect=dispatch):
            result = (first | failing | second).with_user(self.accountant).with_context(
                shopee_wallet_bulk_retry=True).action_retry()
        self.assertEqual((first.state, second.state), ('matched', 'matched'))
        self.assertEqual((failing.state, failing.review_kind), ('to_review', 'config'))
        self.assertEqual(result['tag'], 'display_notification')
        self.assertIn(failing.transaction_id, result['params']['message'])

    def test_suspense_refused_when_escrow_paid(self):
        sn = self.escrow_alias(267123)
        self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 1, order_sn=sn)
        tx._to_review('no_escrow', 'test')
        with self.assertRaises(UserError):
            tx.with_user(self.accountant).action_book_suspense()
        self.assertEqual(tx.state, 'to_review')

    def _second_open_refund(self, escrow):
        invoice = escrow.order_id.invoice_ids.filtered(lambda move: move.move_type == 'out_invoice')
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({
                'journal_id': invoice.journal_id.id, 'reason': 'second',
            })
        self.env['account.move'].browse(reversal.refund_moves()['res_id']).action_post()

    def test_two_open_credit_notes_review(self):
        sn = self.escrow_alias(267123)
        escrow, refund = self.late_refund(sn)
        self._second_open_refund(escrow)
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'credit_note'))
        with self.assertRaises(UserError):
            tx.with_user(self.manager).action_close_credit_note_with_difference()

    def _close_with_difference(self, delta):
        sn = self.escrow_alias(267123)
        escrow, refund = self.late_refund(sn)
        residual = refund.amount_residual
        tx = self.make_tx(T_RR, -(residual + delta), order_sn=sn)
        tx._process_one()
        with self.assertRaises(AccessError):
            tx.with_user(self.accountant).action_close_credit_note_with_difference()
        tx.with_user(self.manager).action_close_credit_note_with_difference()
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'credit_note_diff'))
        payment = tx.booking_id.payment_id
        self.assertEqual(payment.amount, residual + delta)
        write_off = payment.move_id.line_ids.filtered(lambda line: line.account_id == self.adjust)
        self.assertEqual(write_off.balance, delta)
        self.assertTrue(refund.currency_id.is_zero(refund.amount_residual))
        self.assertFalse(escrow.post_release_return)

    def test_close_with_difference_shopee_takes_more(self):
        self._close_with_difference(1000)

    def test_close_with_difference_shopee_takes_less(self):
        self._close_with_difference(-1000)

    def test_positive_rr_goes_to_review(self):
        sn = self.escrow_alias(267123)
        _escrow, refund = self.late_refund(sn)
        tx = self.make_tx(T_RR, refund.amount_residual, order_sn=sn)
        tx._process_one()
        self.assertEqual(tx.state, 'to_review')
        self.assertFalse(tx.booking_id)
        self.assertIn('added money', tx.review_reason)
        with self.assertRaises(UserError):
            tx.with_user(self.manager).action_close_credit_note_with_difference()

    def test_mark_manual_and_reopen(self):
        tx = self.review_tx()
        other_journal_move = self._entry(self.bank)
        with self.assertRaises(UserError):
            tx.with_user(self.accountant).action_mark_manual('handled', other_journal_move)
        move = self._entry(self.wallet)
        tx.with_user(self.accountant).action_mark_manual('handled', move)
        self.assertEqual((tx.state, tx.skip_reason, tx.manual_move_id), ('skipped', 'manual', move))
        self.assertFalse(tx.manual_move_warning)
        move.button_draft()
        tx.invalidate_recordset(['manual_move_warning'])
        self.assertTrue(tx.manual_move_warning)
        with self.assertRaises(AccessError):
            tx.with_user(self.accountant).action_reopen()
        tx.with_user(self.manager).action_reopen()
        self.assertEqual((tx.state, tx.manual_move_id.id), ('new', False))

    def _entry(self, journal):
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': journal.id, 'date': '2026-10-02',
            'line_ids': [
                Command.create({'account_id': journal.default_account_id.id, 'balance': 1, 'name': 'test'}),
                Command.create({'account_id': self.adjust.id, 'balance': -1, 'name': 'test'}),
            ],
        })
        move.action_post()
        return move

    def test_wizard_routes_each_action(self):
        tx = self.review_tx()
        wizard_model = self.env['omni.shopee.wallet.reason.wizard'].with_user(self.manager)
        wizard = wizard_model.create({
            'wallet_tx_id': tx.id, 'action': 'manual', 'reason': 'handled',
        })
        self.assertEqual(wizard.action_confirm(), {'type': 'ir.actions.act_window_close'})
        self.assertEqual(tx.state, 'skipped')
        booked = self.suspense_tx('990101WIZCANCEL')
        wizard_model.create({
            'wallet_tx_id': booked.id, 'action': 'cancel_booking', 'reason': 'mistake',
        }).action_confirm()
        self.assertEqual(booked.state, 'to_review')
        with self.assertRaises(UserError):
            wizard_model.create({
                'state_id': self.wallet_state.id, 'action': 'accept_break', 'reason': 'invalid',
            }).action_confirm()

    def test_accept_break_anchors_at_k(self):
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5), (30, T_FSF, -1)])
        items[1]['current_balance'] += 3
        items[2]['current_balance'] += 3
        with self.serve(items):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
            with self.assertRaises(AccessError):
                self.wallet_state.with_user(self.accountant).action_accept_break('invalid')
            self.wallet_state.with_user(self.manager).action_accept_break('Shopee confirmed the gap')
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        ledger = self.ledger()
        self.assertEqual(len(ledger), 3)
        self.assertIn('Shopee confirmed the gap', ledger[1].chain_break_note)
        self.assertIn('3', ledger[1].chain_break_note)
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref, state.break_accepted_note), (0, False, False))

    # -- accept is refused for a stored-data mismatch (issue #68) ---------------------------------------
    def mismatch_break_with_alert(self):
        """A stored-mismatch break that has reached the alert threshold; returns the sync state."""
        self.store_then_break_on_changed_values(runs=BREAK_ALERT_COUNT)
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_stored_mismatch), (BREAK_ALERT_COUNT, True))
        self.assertTrue(self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK))
        return state

    def assert_break_untouched(self, state, messages):
        """A refused accept leaves no note, no chatter post and keeps the alert open."""
        self.assertFalse(state.break_accepted_note)
        self.assertEqual(state.message_ids, messages)
        self.assertTrue(state.break_tx_ref)
        self.assertTrue(self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK))

    def test_stored_mismatch_break_is_neither_opened_nor_accepted(self):
        state = self.mismatch_break_with_alert()
        messages = state.message_ids
        manager_state = state.with_user(self.manager)
        with self.assertRaisesRegex(UserError, 'cannot be accepted'):
            manager_state.action_open_accept_break()
        with self.assertRaisesRegex(UserError, 'cannot be accepted'):
            manager_state.action_accept_break('Shopee confirmed the data')
        wizard = self.env['omni.shopee.wallet.reason.wizard'].with_user(self.manager).create({
            'state_id': state.id, 'action': 'accept_break', 'reason': 'Shopee confirmed the data'})
        with self.assertRaisesRegex(UserError, 'cannot be accepted'):
            wizard.action_confirm()
        self.assert_break_untouched(state, messages)

    def test_stored_mismatch_break_keeps_the_access_check_first(self):
        state = self.mismatch_break_with_alert()
        for method, args in (('action_open_accept_break', ()), ('action_accept_break', ('reason',))):
            with self.assertRaises(AccessError):
                getattr(state.with_user(self.accountant), method)(*args)

    def test_stored_mismatch_flag_set_while_the_lock_is_awaited_still_refuses(self):
        state = self.wallet_state
        state.sudo().write({'break_count': 1, 'break_tx_ref': '990101000000009903', 'break_info': 'gap'})
        self.env['omni.shopee.wallet.alert']._notify(state, ALERT_BREAK, 'Break', 'gap')
        messages = state.message_ids
        original = type(state)._lock

        def lock_then_record_mismatch(record):
            result = original(record)
            record.sudo().write({'break_stored_mismatch': True})  # a sync run recorded a mismatch meanwhile
            return result

        with patch.object(type(state), '_lock', lock_then_record_mismatch):
            with self.assertRaisesRegex(UserError, 'cannot be accepted'):
                state.with_user(self.manager).action_accept_break('verified')
        self.assert_break_untouched(state, messages)

    def test_unclassified_flag_set_while_the_lock_is_awaited_still_refuses(self):
        state = self.wallet_state
        state.sudo().write({'break_count': 1, 'break_tx_ref': '990101000000009903', 'break_info': 'gap'})
        self.env['omni.shopee.wallet.alert']._notify(state, ALERT_BREAK, 'Break', 'gap')
        messages = state.message_ids
        original = type(state)._lock

        def lock_then_mark_unclassified(record):
            result = original(record)
            record.sudo().write({'break_unclassified': True})  # the upgrade marked the break meanwhile
            return result

        with patch.object(type(state), '_lock', lock_then_mark_unclassified):
            with self.assertRaisesRegex(UserError, 'not been classified yet'):
                state.with_user(self.manager).action_accept_break('verified')
        self.assert_break_untouched(state, messages)

    def test_balance_gap_on_a_stored_transaction_can_still_be_accepted(self):
        items = self.chain(1000, [(10, T_FSF, -30), (30, T_FSF, -5)])
        t1, t2 = items[0], items[1]
        late = self.raw_tx(T_FSF, -2, ts=self.start_ts + 20, balance=968)  # a line dated between T1 and T2
        self.assertTrue(self.sync_at([t1, t2], self.start_ts + 3600))
        self.assertFalse(self.sync_at([t1, late, t2], self.start_ts + 7200))
        state = self.wallet_state
        self.assertEqual((state.break_tx_ref, state.break_stored_mismatch), (str(t2['transaction_id']), False))
        self.assertTrue(state.with_user(self.manager).action_open_accept_break())
        ledger = self.ledger()
        ledger[0]._wallet_write({'state': 'matched'})
        ledger[-1]._wallet_write({'state': 'booked'})
        alerts = self.env['omni.shopee.wallet.alert']

        original = type(ledger).write

        def guard_write(records, vals):
            if records & ledger:
                self.assertFalse(FROZEN_FIELDS.intersection(vals))
            return original(records, vals)

        with patch.object(type(ledger), 'write', guard_write), patch.object(
                type(alerts), '_notify', autospec=True) as notify:
            state.with_user(self.manager).action_accept_break('Late line confirmed by Shopee')
            self.assertEqual(state.break_accepted_note, 'Late line confirmed by Shopee')
            for offset in (7300, 7400):
                self.assertTrue(self.sync_at([t1, late, t2], self.start_ts + offset))
                self.assertEqual((state.break_count, state.break_tx_ref, state.break_stored_mismatch),
                                 (0, False, False))
            notify.assert_not_called()

    def test_accept_break_form_hides_the_button_and_shows_the_flag_for_a_stored_mismatch(self):
        view = self.env['omni.shopee.wallet.sync.state'].with_user(self.manager).get_view(view_type='form')
        form = etree.fromstring(view['arch'])
        button = form.xpath('//button[@name="action_open_accept_break"]')
        self.assertEqual(len(button), 1)
        self.assertEqual(button[0].get('invisible'), (
            'not break_tx_ref or break_accepted_note or break_stored_mismatch or break_unclassified'))
        flag = form.xpath('//group[@string="Chain Break"]/field[@name="break_stored_mismatch"]')
        self.assertEqual(len(flag), 1)
        self.assertEqual(flag[0].get('invisible'), 'not break_stored_mismatch')
        self.assertTrue(self.env['omni.shopee.wallet.sync.state']._fields['break_stored_mismatch'].readonly)
        unclassified = form.xpath('//group[@string="Chain Break"]/field[@name="break_unclassified"]')
        self.assertEqual(len(unclassified), 1)
        self.assertEqual(unclassified[0].get('invisible'), 'not break_unclassified')
        self.assertTrue(self.env['omni.shopee.wallet.sync.state']._fields['break_unclassified'].readonly)

    # -- breaks recorded before the upgrade stay blocked until the next sync classifies them (issue #68) ---
    def run_upgrade_migration(self):
        """Run the 20.0.1.0.1 post-migration on the test database, as the module upgrade does."""
        path = Path(__file__).resolve().parents[1] / 'migrations' / '20.0.1.0.1' / 'post-unclassified-breaks.py'
        spec = importlib.util.spec_from_file_location('wallet_post_unclassified_breaks', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.env.flush_all()
        module.migrate(self.env.cr, '20.0.1.0.0')
        self.env.invalidate_all()

    def break_before_the_upgrade(self, reread):
        """A break with an open alert as the old code left it: neither flag exists yet. Returns the sync state."""
        for run in range(BREAK_ALERT_COUNT):
            self.assertFalse(self.sync_at(reread, self.start_ts + 7200 + run))
        state = self.wallet_state
        self.assertTrue(state.break_tx_ref)
        self.assertTrue(self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK))
        state.sudo().write({'break_stored_mismatch': False, 'break_unclassified': False})
        return state

    def assert_accept_refused_until_classified(self, state):
        messages = state.message_ids
        manager_state = state.with_user(self.manager)
        with self.assertRaisesRegex(UserError, 'not been classified yet'):
            manager_state.action_open_accept_break()
        with self.assertRaisesRegex(UserError, 'not been classified yet'):
            manager_state.action_accept_break('Shopee confirmed the data')
        self.assert_break_untouched(state, messages)

    def test_upgrade_blocks_accepting_an_old_stored_mismatch_break_until_the_sync_classifies_it(self):
        stored = self.store_then_break_on_changed_values()
        changed = dict(stored, amount=-10.0, current_balance=990.0)
        state = self.break_before_the_upgrade([changed])
        self.assertFalse(state.break_stored_mismatch)  # what the old code stored: no classification at all
        self.run_upgrade_migration()
        self.assertTrue(state.break_unclassified)
        self.assert_accept_refused_until_classified(state)
        self.assertFalse(self.sync_at([changed], self.start_ts + 9000))  # the first sync classifies it again
        state = self.wallet_state
        self.assertEqual((state.break_unclassified, state.break_stored_mismatch), (False, True))
        messages = state.message_ids
        with self.assertRaisesRegex(UserError, 'cannot be accepted'):
            state.with_user(self.manager).action_accept_break('Shopee confirmed the data')
        self.assert_break_untouched(state, messages)

    def test_upgrade_lets_an_old_balance_gap_break_be_accepted_once_the_sync_classified_it(self):
        t1, _late, t2, reread = self.late_line_between_stored_transactions()
        state = self.break_before_the_upgrade(reread)
        self.run_upgrade_migration()
        self.assertTrue(state.break_unclassified)
        self.assert_accept_refused_until_classified(state)
        self.assertFalse(self.sync_at(reread, self.start_ts + 9000))
        state = self.wallet_state
        self.assertEqual((state.break_unclassified, state.break_stored_mismatch, state.break_tx_ref),
                         (False, False, str(t2['transaction_id'])))
        self.assertTrue(state.with_user(self.manager).action_open_accept_break())
        state.with_user(self.manager).action_accept_break('Late line confirmed by Shopee')
        self.assertEqual(state.break_accepted_note, 'Late line confirmed by Shopee')
        self.assertFalse(self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK))
        self.assertEqual(self.ledger()[0].transaction_id, str(t1['transaction_id']))

    def test_upgrade_marks_only_the_breaks_that_are_open(self):
        state = self.wallet_state
        self.run_upgrade_migration()
        self.assertFalse(state.break_unclassified)  # no break: nothing to classify
        state.sudo().write({'break_count': 1, 'break_tx_ref': '990101000000009904', 'break_info': 'gap'})
        self.run_upgrade_migration()
        self.assertTrue(state.break_unclassified)
        state.sudo().write({'break_unclassified': False, 'break_stored_mismatch': True})
        self.run_upgrade_migration()
        self.assertFalse(state.break_unclassified)  # already classified by the new code

    def test_a_clean_sync_clears_the_not_classified_mark(self):
        items = self.chain(1000, [(10, T_FSF, -30)])
        state = self.wallet_state
        state.sudo().write({'break_count': 2, 'break_tx_ref': '990101000000009905', 'break_info': 'gap',
                            'break_unclassified': True})
        self.assertTrue(self.sync_at(items, self.start_ts + 3600))
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref, state.break_unclassified), (0, False, False))

    def test_accepted_breaks_hold_on_overlapping_resyncs(self):
        base = int(time.time()) - 20 * 3600 - self.start_ts
        items = self.chain(0, [(base, T_FSF, -30), (base + 60, T_FSF, -5),
                               (base + 120, T_FSF, -1), (base + 180, T_FSF, -2)])
        for item in items[1:]:
            item['current_balance'] += 3
        items[3]['current_balance'] += 4
        manager_state = self.wallet_state.with_user(self.manager)
        with self.serve(items):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
            manager_state.action_accept_break('gap 1')
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
            manager_state.action_accept_break('gap 2')
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
            for _run in range(2):
                self.assertTrue(self.shopee_store._shopee_wallet_sync())
        ledger = self.ledger()
        self.assertEqual(len(ledger), 4)
        self.assertIn('gap 1', ledger[1].chain_break_note)
        self.assertIn('gap 2', ledger[3].chain_break_note)
        self.assertEqual(self.wallet_state.break_count, 0)

    def test_read_only_user_can_post_an_audit_note_with_the_real_author(self):
        tx = self.review_tx().with_user(self.accountant)
        state = self.wallet_state.with_user(self.accountant)
        tx.message_post(body='transaction audit')
        state.message_post(body='state audit')
        self.assertEqual(tx.message_ids[:1].author_id, self.accountant.partner_id)
        self.assertEqual(state.message_ids[:1].author_id, self.accountant.partner_id)

    def test_pure_accounting_manager_opens_the_break_activity_and_accepts_the_break(self):
        state = self.wallet_state
        _t1, _late, _t2, reread = self.late_line_between_stored_transactions()
        self.assertFalse(self.sync_at(reread, self.start_ts + 7200))
        self.env['omni.shopee.wallet.alert']._notify(state, ALERT_BREAK, 'Break', 'gap')
        action = state.with_user(self.manager_plain).action_open_accept_break()
        self.assertEqual(action['res_model'], 'omni.shopee.wallet.reason.wizard')
        other_lang = self.env['res.lang'].search([('code', '!=', self.manager_plain.lang)], limit=1)
        other_lang.active = True
        self.manager_plain.lang = other_lang.code
        state.with_user(self.manager_plain).action_accept_break('verified')
        self.assertFalse(self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK))

    def test_accept_break_by_a_manager_who_did_not_create_the_activity(self):
        state = self.wallet_state
        self.shopee_store.alert_user_ids = [Command.set(self.accountant.ids)]
        _t1, _late, _t2, reread = self.late_line_between_stored_transactions()
        self.assertFalse(self.sync_at(reread, self.start_ts + 7200))
        self.env['omni.shopee.wallet.alert']._notify(state, ALERT_BREAK, 'Break', 'gap')
        activity = self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK)
        self.assertEqual(activity.user_id, self.accountant)
        self.assertNotEqual(activity.user_id, self.manager_plain)
        state.with_user(self.manager_plain).action_accept_break('verified')
        self.assertFalse(self.env['omni.shopee.wallet.alert']._open_activities(state, ALERT_BREAK))

    def test_cancel_booking_reads_suspense_under_the_caller_env(self):
        tx = self.suspense_tx()
        seen = []
        lock_model = type(self.env['omni.shopee.wallet.order.lock'])
        original = lock_model._active_suspense_txs

        def active(records, *args, **kwargs):
            seen.append((records.env.uid, records.env.su))
            return original(records, *args, **kwargs)

        with patch.object(lock_model, '_active_suspense_txs', autospec=True, side_effect=active):
            tx.with_user(self.manager).action_cancel_booking('verified')
        self.assertEqual(seen, [(self.manager.id, False)])

    def test_cancel_booking_documents_are_cancelled_by_the_real_manager(self):
        tx = self.suspense_tx('990101ACTCXL2')
        calls = []
        move_model = type(self.env['account.move'])
        original_draft = move_model.button_draft
        original_cancel = move_model.button_cancel

        def draft(records):
            calls.append(('draft', records.env.uid, records.env.su))
            return original_draft(records)

        def cancel(records):
            calls.append(('cancel', records.env.uid, records.env.su))
            return original_cancel(records)

        with patch.object(move_model, 'button_draft', autospec=True, side_effect=draft), \
                patch.object(move_model, 'button_cancel', autospec=True, side_effect=cancel):
            tx.with_user(self.manager).action_cancel_booking('verified')
        self.assertEqual(calls, [('draft', self.manager.id, False), ('cancel', self.manager.id, False)])

    def test_manual_book_suspense_creates_the_entry_with_the_real_accountant(self):
        tx = self.review_tx()
        tx.with_user(self.accountant).action_book_suspense()
        self.assertEqual((tx.booking_id.move_id.create_uid, tx.booking_id.move_id.state),
                         (self.accountant, 'posted'))

    def test_close_credit_note_with_difference_runs_as_the_manager_not_superuser(self):
        sn = self.escrow_alias(267123)
        _escrow, refund = self.late_refund(sn)
        tx = self.make_tx(T_RR, -(refund.amount_residual + 1000), order_sn=sn)
        tx._process_one()
        seen = []
        tx_model = type(self.Tx)
        original = tx_model._close_credit_note

        def close(records, *args, **kwargs):
            seen.append((records.env.uid, records.env.su))
            return original(records, *args, **kwargs)

        with patch.object(tx_model, '_close_credit_note', autospec=True, side_effect=close):
            tx.with_user(self.manager).action_close_credit_note_with_difference()
        self.assertEqual((seen, tx.booking_id.payment_id.create_uid),
                         ([(self.manager.id, False)], self.manager))

    def test_manual_actions_leave_no_grant_behind(self):
        tx = self.suspense_tx('990101ACTCXL3')
        tx.with_user(self.manager).action_cancel_booking('verified')
        self.assertFalse(self.env.cr.cache.get(GRANTS_KEY))

    def test_legitimate_cancel_passes_the_guard_and_leaves_the_guard_closed_after(self):
        tx = self.suspense_tx('990101ACTCXL4')
        move = tx.booking_id.move_id
        tx.with_user(self.manager).action_cancel_booking('verified')
        self.assertEqual(move.state, 'cancel')
        with self.assertRaises(UserError):
            move.with_user(self.manager).button_draft()

    def test_manual_actions_use_the_company_of_each_transaction(self):
        self.accountant.write({'company_ids': [Command.link(self.company_b.id)]})
        foreign_store = self.foreign_store
        values = {
            'store_id': foreign_store.id, 'transaction_id': '990101000000009991',
            'sequence_key': '990101000000009991', 'create_time': '2026-10-01 00:00:00',
            'local_date': '2026-10-01', 'transaction_type': T_ESCROW_ADD,
            'currency_id': self.env.ref('base.VND').id, 'amount': 1, 'current_balance': 1,
        }
        foreign = self.Tx.sudo().create(values)
        foreign._to_review('unknown_type', 'test')
        records = (self.review_tx() | foreign).with_user(self.accountant).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id])
        self.assertEqual([tx.env.company for tx in records._wallet_action_scope()],
                         [self.company, self.company_b])
        records.action_mark_manual('handled as a multi-company batch')
        self.assertEqual(records.mapped('state'), ['skipped', 'skipped'])
        self.assertEqual(records.mapped('skip_reason'), ['manual', 'manual'])

    def test_reconcile_and_partial_removal_run_as_the_real_manager(self):
        sn = self.escrow_alias(267123)
        _escrow, refund = self.late_refund(sn)
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=sn)
        tx._process_one()
        calls = []
        partial_model = type(self.env['account.partial.reconcile'])
        original = partial_model.unlink

        def unlink(records):
            calls.append((records.env.uid, records.env.su, records.env.company.id))
            return original(records)

        with patch.object(partial_model, 'unlink', autospec=True, side_effect=unlink):
            tx.with_user(self.manager).action_cancel_booking('verified')
        self.assertTrue(calls)
        self.assertEqual(set(calls), {(self.manager.id, False, self.company.id)})

    def test_cancel_booking_survives_an_internal_with_user_call(self):
        tx = self.suspense_tx('990101ACTCXL5')
        move_model = type(self.env['account.move'])
        original = move_model.button_draft

        def draft(records):
            return original(records.with_user(records.env.user))

        with patch.object(move_model, 'button_draft', autospec=True, side_effect=draft):
            tx.with_user(self.manager).action_cancel_booking('verified')
        self.assertEqual(tx.state, 'to_review')

    # -- Task 8: opening reset, now on the sync state --------------------------------------------------
    def reset(self, user=None):
        state = self.wallet_state
        return (state.with_user(user) if user else state).action_reset_opening()

    def test_reset_opening(self):
        self.make_tx(T_FSF, -1)
        self.init_opening(500.0)
        self.env['omni.shopee.wallet.balance.check'].sudo().create({
            'store_id': self.shopee_store.id, 'date': '2026-10-02',
            'currency_id': self.shopee_store._shopee_wallet_currency().id, 'status': 'ok'})
        self.wallet_state.sudo().write({
            'break_count': 2, 'break_tx_ref': '990101BRK', 'break_info': 'x', 'break_accepted_note': 'y',
            'break_stored_mismatch': True, 'break_unclassified': True})
        with self.assertRaises(AccessError):
            self.reset(self.accountant)
        self.assertTrue(self.wallet_state.opening_set)
        self.reset(self.manager)
        state = self.wallet_state
        self.assertEqual((state.opening_set, state.opening_balance, state.last_create_time, state.break_count),
                         (False, 0.0, False, 0))
        self.assertFalse(state.break_tx_ref or state.break_info or state.break_accepted_note)
        self.assertFalse(state.break_stored_mismatch)
        self.assertFalse(state.break_unclassified)
        self.assertFalse(self.Tx.search([('store_id', '=', self.shopee_store.id)]))
        self.assertFalse(self.env['omni.shopee.wallet.balance.check'].search(
            [('store_id', '=', self.shopee_store.id)]))
        self.assertIn(self.manager.name, state.message_ids[:1].body)
        self.shopee_store.shopee_wallet_start_date = '2026-09-15'      # the start date is editable again

    def test_reset_opening_refused_with_bookings(self):
        tx = self.make_tx(T_FSF, -1)
        tx._process_one()
        with self.assertRaises(UserError):                              # booked
            self.reset(self.manager)
        tx.with_user(self.manager).action_cancel_booking('reset')
        with self.assertRaises(UserError):                              # booking history stays attached
            self.reset(self.manager)
        self.assertTrue(self.Tx.search([('store_id', '=', self.shopee_store.id)]))
        self.assertTrue(self.wallet_state.opening_set)

    def test_other_company_user_cannot_act(self):  # X1
        tx = self.review_tx()
        self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': '990101ACTCXLB', 'state': 'skipped',
            'skip_reason': 'cancelled_empty'})
        booked = self.make_tx(T_ESCROW_MINUS, -10, order_sn='990101ACTCXLB')
        booked._process_one()
        user_b = self.acc_manager_b
        calls = (
            lambda: tx.with_user(user_b).action_book_suspense(),
            lambda: tx.with_user(user_b).action_retry(),
            lambda: tx.with_user(user_b).action_mark_manual('x'),
            lambda: tx.with_user(user_b).action_close_credit_note_with_difference(),
            lambda: booked.with_user(user_b).action_cancel_booking('x'),
            lambda: self.wallet_state.with_user(user_b).action_accept_break('x'),
            lambda: self.wallet_state.with_user(user_b).action_reset_opening(),
        )
        for index, call in enumerate(calls):
            with self.subTest(call=index), self.assertRaises(AccessError):
                call()
        self.assertEqual(booked.state, 'booked')
        self.assertEqual(tx.state, 'to_review')

    def test_pure_manager_resets_the_opening_balance_when_allowed_ordinary_accountant_and_foreign_user_cannot(self):
        """N2: only an accounting manager of the store's company; the others are refused before anything is read or
        deleted, and a busy state lock stops the reset with nothing removed."""
        tx = self.make_tx(T_FSF, -1)
        for user in (self.accountant, self.billing, self.accountant_b, self.acc_manager_b):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.reset(user)
            self.assertTrue(self.wallet_state.opening_set)
            self.assertTrue(tx.exists())
        # multi-company manager who has not selected the store's company in the switcher
        with self.assertRaises(AccessError):
            self.wallet_state.with_user(self.manager).with_context(
                allowed_company_ids=self.company_b.ids).action_reset_opening()
        self.assertTrue(tx.exists())
        state_model = type(self.wallet_state)
        with patch.object(state_model, '_lock', autospec=True, return_value=False) as lock, \
                self.assertRaises(UserError):
            self.reset(self.manager)
        lock.assert_called_once()
        self.assertTrue(tx.exists())
        self.assertTrue(self.wallet_state.opening_set)
        self.reset(self.manager)
        self.assertFalse(tx.exists())
        self.assertFalse(self.wallet_state.opening_set)

    def test_reset_opening_checks_bookings_after_the_lock_and_without_the_callers_rights(self):
        """SA7 8.2-2: the guard reads with sudo after the lock, so a record rule can never hide a booking from it."""
        tx = self.make_tx(T_FSF, -1)
        tx._process_one()
        order = []
        state_model = type(self.wallet_state)
        original_lock = state_model._lock
        tx_model = type(self.Tx)
        original_count = tx_model.search_count

        def lock(state):
            order.append('lock')
            return original_lock(state)

        def count(model, domain, *args, **kwargs):
            order.append(('count', model.env.su))
            return original_count(model, domain, *args, **kwargs)

        with patch.object(state_model, '_lock', autospec=True, side_effect=lock), \
                patch.object(tx_model, 'search_count', autospec=True, side_effect=count), \
                self.assertRaises(UserError):
            self.reset(self.manager)
        self.assertEqual(order[0], 'lock')
        self.assertIn(('count', True), order)

    def test_bulk_retry_lets_transient_database_and_queue_errors_through(self):
        """QA Task 7 gap: only business errors are collected per record; a database or retryable-job error must
        leave the action (and the whole transaction) instead of being reported as one failed line."""
        tx = self.review_tx()
        tx_model = type(self.Tx)
        for error in (psycopg2.errors.SerializationFailure('serialize'), RetryableJobError('busy')):
            with self.subTest(error=type(error).__name__):
                with patch.object(tx_model, '_retry_one', autospec=True, side_effect=error), \
                        mute_logger('odoo.sql_db'), self.assertRaises(type(error)):
                    tx.with_user(self.accountant).with_context(shopee_wallet_bulk_retry=True).action_retry()


class TestWalletAcceptedGap(WalletSyncCase):

    def accept_gap(self):
        t1, late, t2, reread = self.late_line_between_stored_transactions()
        self.assertFalse(self.sync_at(reread, self.start_ts + 7200))
        self.wallet_state.with_user(self.manager).action_accept_break('Confirmed by Shopee')
        return t1, late, t2, reread

    def test_accepted_gap_still_blocks_a_stored_mismatch(self):
        t1, late, t2, _reread = self.accept_gap()
        changed = dict(t2, amount=t2['amount'] - 1, current_balance=t2['current_balance'] - 1)
        self.assertFalse(self.sync_at([t1, late, changed], self.start_ts + 7300))
        state = self.wallet_state
        self.assertEqual((state.break_tx_ref, state.break_stored_mismatch), (str(t2['transaction_id']), True))
        self.assertFalse(state.break_accepted_note)
        with self.assertRaisesRegex(UserError, 'cannot be accepted'):
            state.with_user(self.manager).action_accept_break('Try to approve changed values')

    def test_changed_gap_requires_new_approval(self):
        t1, late, t2, reread = self.accept_gap()
        self.assertTrue(self.sync_at(reread, self.start_ts + 7300))
        extra = self.raw_tx(T_FSF, -1, ts=self.start_ts + 25, balance=967)
        self.assertFalse(self.sync_at([t1, late, extra, t2], self.start_ts + 7400))
        state = self.wallet_state
        self.assertEqual((state.break_tx_ref, state.break_stored_mismatch, state.break_accepted_note),
                         (str(t2['transaction_id']), False, False))
        gap = self.env['omni.shopee.wallet.accepted.gap'].search([('store_id', '=', self.shopee_store.id)])
        self.assertEqual((gap.amount, gap.current_balance, gap.prev_balance, gap.gap), (-5, 965, 968, 2))
        self.assertEqual((gap.accepted_uid, gap.sync_state_id, gap.break_type), (self.manager, state, 'balance_gap'))
        self.assertTrue(gap.accepted_date)
        state.with_user(self.manager).action_accept_break('Confirmed a second time')
        self.assertEqual((gap.prev_balance, gap.gap, gap.reason), (967, 3, 'Confirmed a second time'))
        self.assertTrue(self.sync_at([t1, late, extra, t2], self.start_ts + 7500))

    def test_approvals_are_store_scoped_and_reset_only_clears_its_store(self):
        _t1, _late, t2, reread = self.accept_gap()
        twin = self.env['omni.store'].create({
            'name': 'Wallet twin', 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': 'wallet-approval-twin',
        })
        items = twin._shopee_wallet_normalize_slice(reread)
        twin_state = twin._shopee_wallet_state()
        self.assertFalse(twin._shopee_wallet_store_slice(twin_state, items, self.start_ts, self.start_ts + 7200))
        twin_state.with_user(self.manager).action_accept_break('Confirmed for the second store')
        gaps = self.env['omni.shopee.wallet.accepted.gap']
        domain = [('transaction_id', '=', str(t2['transaction_id']))]
        self.assertEqual(gaps.search(domain).store_id, self.shopee_store | twin)
        self.wallet_state.with_user(self.manager).action_reset_opening()
        self.assertEqual(gaps.search(domain).store_id, twin)

    def test_accounting_users_can_read_but_cannot_edit_approvals(self):
        self.accept_gap()
        readonly = new_test_user(self.env, login='wallet_gap_readonly', groups='account.group_account_readonly',
                                 company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        gaps = self.env['omni.shopee.wallet.accepted.gap']
        domain = [('store_id', '=', self.shopee_store.id)]
        approval = gaps.search(domain)
        for user in (readonly, self.accountant):
            self.assertEqual(gaps.with_user(user).search(domain).reason, 'Confirmed by Shopee')
        new_vals = {'store_id': self.shopee_store.id, 'transaction_id': 'other', 'reason': 'Unauthorized'}
        for user in (readonly, self.accountant, self.manager):
            gap = approval.with_user(user)
            with self.assertRaises(AccessError):
                gap.write({'reason': 'Changed'})
            with self.assertRaises(AccessError):
                gap.unlink()
            with self.assertRaises(AccessError):
                gaps.with_user(user).create(new_vals)
        self.assertFalse(gaps.with_user(self.accountant_b).search(domain))

    @staticmethod
    def gap_migration():
        path = Path(__file__).resolve().parents[1] / 'migrations' / '20.0.1.0.3' / 'post-accepted-gaps.py'
        spec = importlib.util.spec_from_file_location('wallet_post_accepted_gaps', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def upgrade_with_pending_approval(self, reason='Accepted before the upgrade'):
        """The sync state as the old code left it after an accept: the reason and the transaction ID sit on the
        state only, nothing on any ledger line and no snapshot. Runs the 20.0.1.0.3 migration; returns the state."""
        state = self.wallet_state
        self.assertTrue(state.break_tx_ref)
        state.sudo().write({'break_snapshot': False, 'break_unclassified': False, 'break_accepted_note': reason})
        self.env['omni.shopee.wallet.accepted.gap'].sudo().search([]).unlink()
        self.env.flush_all()
        self.gap_migration().migrate(self.env.cr, '20.0.1.0.2')
        self.env.invalidate_all()
        return self.wallet_state

    def test_balanced_chain_needs_no_approval_after_a_compensating_line(self):
        t1, late, t2, reread = self.accept_gap()
        self.assertTrue(self.sync_at(reread, self.start_ts + 7300))
        compensation = self.raw_tx(T_FSF, 2, ts=self.start_ts + 25, balance=970)  # makes the gap at t2 zero
        self.assertTrue(self.sync_at([t1, late, compensation, t2], self.start_ts + 7400))
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref), (0, False))
        self.assertEqual(len(self.ledger()), 4)
        self.assertFalse(self.alerts(ALERT_BREAK))
        self.assertTrue(self.sync_at([t1, late, compensation, t2], self.start_ts + 7500))

    def test_stored_mismatch_still_stops_a_balanced_approved_transaction(self):
        t1, late, t2, _reread = self.accept_gap()
        compensation = self.raw_tx(T_FSF, 2, ts=self.start_ts + 25, balance=970)
        changed = dict(t2, amount=t2['amount'] - 1, current_balance=t2['current_balance'] - 1)
        self.assertFalse(self.sync_at([t1, late, compensation, changed], self.start_ts + 7400))
        self.assertEqual((self.wallet_state.break_tx_ref, self.wallet_state.break_stored_mismatch),
                         (str(t2['transaction_id']), True))

    def test_upgrade_keeps_a_pending_approval_on_a_stored_transaction(self):
        _t1, _late, t2, reread = self.late_line_between_stored_transactions()
        self.assertFalse(self.sync_at(reread, self.start_ts + 7200))
        state = self.upgrade_with_pending_approval()
        gap = self.env['omni.shopee.wallet.accepted.gap'].search([('store_id', '=', self.shopee_store.id)])
        self.assertEqual((gap.transaction_id, gap.reason), (str(t2['transaction_id']), 'Accepted before the upgrade'))
        self.assertEqual((gap.amount, gap.current_balance), (t2['amount'], t2['current_balance']))
        self.assertEqual(state.break_accepted_note, 'Accepted before the upgrade')
        self.assertTrue(self.sync_at(reread, self.start_ts + 7300))  # no second approval is asked for
        self.assertEqual((self.wallet_state.break_count, self.wallet_state.break_tx_ref), (0, False))
        self.assertTrue(self.sync_at(reread, self.start_ts + 7400))

    def test_upgrade_keeps_a_pending_approval_on_a_transaction_not_stored_yet(self):
        t1 = self.chain(1000, [(10, T_FSF, -30)])[0]
        self.assertTrue(self.sync_at([t1], self.start_ts + 3600))
        t2 = self.raw_tx(T_FSF, -5, ts=self.start_ts + 30, balance=968)  # 3 more than the chain gives
        self.assertFalse(self.sync_at([t1, t2], self.start_ts + 7200))
        self.assertFalse(self.Tx.search([('transaction_id', '=', str(t2['transaction_id']))]))
        self.upgrade_with_pending_approval()
        gap = self.env['omni.shopee.wallet.accepted.gap'].search([('store_id', '=', self.shopee_store.id)])
        self.assertEqual((gap.transaction_id, gap.reason), (str(t2['transaction_id']), 'Accepted before the upgrade'))
        self.assertTrue(self.sync_at([t1, t2], self.start_ts + 7300))
        self.assertEqual((self.wallet_state.break_count, self.wallet_state.break_tx_ref), (0, False))
        self.assertIn('Accepted before the upgrade', self.ledger()[-1].chain_break_note)
        self.assertTrue(self.sync_at([t1, t2], self.start_ts + 7400))

    def test_upgrade_does_not_let_an_old_approval_hide_a_changed_stored_transaction(self):
        t1, late, t2, reread = self.late_line_between_stored_transactions()
        self.assertFalse(self.sync_at(reread, self.start_ts + 7200))
        self.upgrade_with_pending_approval()
        changed = dict(t2, amount=t2['amount'] - 1, current_balance=t2['current_balance'] - 1)
        self.assertFalse(self.sync_at([t1, late, changed], self.start_ts + 7300))
        state = self.wallet_state
        self.assertEqual((state.break_tx_ref, state.break_stored_mismatch), (str(t2['transaction_id']), True))

    def test_legacy_approval_is_backfilled_once(self):
        _t1, _late, t2, reread = self.late_line_between_stored_transactions()
        tx = self.ledger()[-1]
        tx.sudo().chain_break_note = 'Legacy approval'
        self.assertTrue(self.sync_at(reread, self.start_ts + 7200))
        gaps = self.env['omni.shopee.wallet.accepted.gap']
        domain = [('store_id', '=', self.shopee_store.id), ('transaction_id', '=', str(t2['transaction_id']))]
        self.assertFalse(gaps.search(domain))

        module = self.gap_migration()

        self.env.flush_all()
        module.migrate(self.env.cr, '20.0.1.0.2')
        approval = gaps.search(domain)
        self.assertEqual(approval.reason, 'Legacy approval')
        self.assertEqual((approval.amount, approval.current_balance), (tx.amount, tx.current_balance))
        self.assertFalse(approval.accepted_date)
        tx.sudo().chain_break_note = 'Different legacy note'
        self.env.flush_all()
        module.migrate(self.env.cr, '20.0.1.0.2')
        approval.invalidate_recordset()
        self.assertEqual(gaps.search(domain), approval)
        self.assertEqual(approval.reason, 'Legacy approval')
        tx.sudo().chain_break_note = False
        self.assertTrue(self.sync_at(reread, self.start_ts + 7300))

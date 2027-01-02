# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-class-docstring,missing-function-docstring,too-many-public-methods
# pylint: disable=invalid-name,import-error,no-name-in-module
"""Daily wallet / journal balance check, the dirty-day worklist and its access rules (Task 8)."""
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch

import importlib.util
from pathlib import Path

from odoo import fields
from odoo.exceptions import AccessError
from odoo.fields import Command

from ..const import T_ADJ_CENTER, T_ESCROW_ADD, T_ESCROW_MINUS, T_FSF
from .common import ShopeeWalletCase

OCT1 = date(2026, 10, 1)
OCT2 = date(2026, 10, 2)


class TestWalletBalance(ShopeeWalletCase):

    @property
    def sn(self):
        return self.escrow_alias(278080)   # its Phase 7 payment falls on 2 October

    def check(self, day, date_from=None):
        Check = self.env['omni.shopee.wallet.balance.check']
        Check._recompute(self.shopee_store, date_from or day, day)
        return Check.search([('store_id', '=', self.shopee_store.id), ('date', '=', day)])

    def manual_entry(self, day, amount):
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'date': day,
            'line_ids': [Command.create({'account_id': self.wallet.default_account_id.id, 'balance': amount,
                                         'name': 'manual'}),
                         Command.create({'account_id': self.adjust.id, 'balance': -amount, 'name': 'manual'})]})
        move.action_post()
        return move

    def test_ok_after_match(self):
        self.init_opening(1000)
        self.settle_escrow(self.sn)
        tx = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn, balance=1000 + 278080)
        self.assertEqual(self.check(OCT2).status, 'pending')
        tx._process_one()
        check = self.check(OCT2)
        self.assertEqual((check.wallet_movement, check.journal_movement, check.difference, check.status),
                         (278080, 278080, 0, 'ok'))
        self.assertEqual(self.check(OCT1).status, 'ok')

    def test_pending_wins_over_a_zero_difference(self):
        self.init_opening(0)
        plus = self.make_tx(T_ADJ_CENTER, 100, balance=100)
        minus = self.make_tx(T_FSF, -100, balance=0)
        check = self.check(OCT2)
        self.assertEqual((check.difference, check.unprocessed_count, check.status), (0, 2, 'pending'))
        plus._process_one()
        minus._process_one()
        self.assertEqual(self.check(OCT2).status, 'ok')

    def test_days_beyond_chain_break_watermark_stay_pending(self):
        self.init_opening(50)
        self.wallet_state.write({
            'last_create_time': datetime.combine(OCT2, time.min),
            'break_count': 1,
            'break_tx_ref': '990101BREAK01',
        })
        oct3 = OCT2 + timedelta(days=1)
        checks = self.env['omni.shopee.wallet.balance.check']._recompute(self.shopee_store, OCT1, oct3)
        checks = checks.sorted('date')

        self.assertEqual(checks.mapped('date'), [OCT1, OCT2, oct3])
        self.assertEqual(checks.mapped('opening_gap'), [-50, -50, -50])
        self.assertEqual(checks.mapped('residual'), [0, 0, 0])
        self.assertEqual(checks.mapped('status'), ['ok', 'pending', 'pending'])

    def test_failed_sync_marks_lagging_days_pending_and_recovery_clears_them(self):
        """A failed sync without a chain break keeps lagging days pending, and recovery clears them all."""
        from odoo.addons.omni_shopee.exceptions import ShopeeAPIError  # pylint: disable=import-outside-toplevel
        today = self.shopee_store._shopee_local_date(fields.Datetime.now())
        lag_start = today - timedelta(days=3)
        self.shopee_store.shopee_wallet_start_date = lag_start
        self.init_opening(0)
        self.wallet_state.sudo().write({
            'last_create_time': datetime.combine(lag_start, time(2, 0)),
        })
        # Pre-existing ok checks before the sync failure must be recomputed to pending via dirty date.
        Check = self.env['omni.shopee.wallet.balance.check']
        Check._recompute(self.shopee_store, lag_start, today)
        self.assertEqual(
            Check.search([('store_id', '=', self.shopee_store.id), ('date', '>=', lag_start)]).mapped('status'),
            ['ok'] * 4,
        )
        # Sync fails with an API error (no chain break): recompute must mark all lagging days pending.
        with patch.object(type(self.shopee_store), '_shopee_wallet_list_window',
                          side_effect=ShopeeAPIError('get_wallet_transaction_list', 'error_server', 'outage')):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertTrue(self.wallet_state.sync_incomplete)
        self.assertFalse(self.wallet_state.break_tx_ref)

        self.shopee_store._shopee_wallet_recompute()
        checks = Check.search([('store_id', '=', self.shopee_store.id), ('date', '>=', lag_start)]).sorted('date')
        self.assertEqual(len(checks), 4)
        self.assertEqual(checks.mapped('status'), ['pending'] * 4)

        # Sync recovers with no new transactions: recompute must clear even older pending days (> yesterday).
        with patch.object(type(self.shopee_store), '_shopee_wallet_list_window', return_value=[]):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.wallet_state.sync_incomplete)
        self.shopee_store._shopee_wallet_recompute()
        checks = Check.search([('store_id', '=', self.shopee_store.id), ('date', '>=', lag_start)]).sorted('date')
        self.assertEqual(checks.mapped('status'), ['ok'] * 4)

    def test_mismatch_when_nothing_explains_it(self):
        self.init_opening(0)
        self.manual_entry(OCT2, 50)
        check = self.check(OCT2)
        self.assertEqual((check.residual, check.unprocessed_count, check.status), (-50, 0, 'mismatch'))

    def test_payment_before_start_explained(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn, release_time=datetime(2026, 10, 1, 16, 59, 59))   # 23:59:59 local: 1 October
        self.init_opening(1000)
        tx = self.make_tx(T_ESCROW_ADD, 278080, ts=1790874000, order_sn=self.sn, balance=1000 + 278080)  # 00:00 2 Oct
        tx._process_one()
        self.assertEqual((tx.state, tx.local_date, tx.payment_id.date), ('matched', OCT2, OCT1))
        check = self.check(OCT2)
        self.assertEqual((check.wallet_movement, check.journal_movement, check.timing_amount, check.status),
                         (278080, 0, 278080, 'ok'))
        self.assertEqual(check.opening_gap, 278080 - 1000)
        self.assertEqual(self.Tx.search(check.action_open_timing()['domain']), tx)

    def test_matched_payment_same_day_is_not_used_twice(self):
        self._check_single_payment(0, 0)

    def test_matched_payment_next_day_is_not_used_twice(self):
        self._check_single_payment(86400, -278080)

    def _check_single_payment(self, delay, timing):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn)
        pre = self.make_tx(T_ESCROW_ADD, 278080, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.init_opening(1000)
        tx = self.make_tx(T_ESCROW_ADD, 278080, ts=1790874000 + delay, order_sn=self.sn, balance=279080)
        tx._process_one()
        self.assertEqual((tx.state, tx.payment_id.date), ('matched', OCT2))
        check = self.check(OCT2)
        self.assertEqual((check.status, check.timing_amount, check.residual), ('pending', timing, 0))
        self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), pre)
        dirty = self.env['omni.shopee.wallet.dirty.date']
        dirty.search([]).unlink()
        check._mark_pre_start_payments()  # Same filter as the upgrade.
        self.assertEqual(dirty.search([('store_id', '=', self.shopee_store.id)]).mapped('date'), [OCT2])

    def test_pre_start_wallet_line_explained(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn, release_time=datetime(2026, 10, 1, 17, 0, 0))     # 00:00:00 local: 2 October
        pre = self.make_tx(T_ESCROW_ADD, 278080, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.assertTrue(pre.pre_start)
        self.init_opening(1000 + 278080)
        check = self.check(OCT2)
        self.assertEqual((check.wallet_movement, check.journal_movement, check.timing_amount, check.status),
                         (0, 278080, -278080, 'ok'))
        self.assertEqual(check.unprocessed_count, 0)
        self.assertEqual(self.Tx.search(check.action_open_timing()['domain']), pre)

    def test_audit_timing_amount(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn, release_time=datetime(2026, 10, 1, 17, 0, 0))
        pre = self.make_tx(T_ESCROW_ADD, 200000, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.init_opening(0)
        check = self.check(OCT2)
        self.assertEqual((check.status, check.timing_amount, check.residual, check.opening_gap),
                         ('pending', 0, -278080, 0))
        self.assertFalse(self.Tx.search(check.action_open_timing()['domain']))
        self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), pre)

    def test_pre_start_wrong_sign_or_currency_needs_review(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn)
        pre = self.make_tx(T_ESCROW_MINUS, -278080, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.init_opening(1000)
        check = self.check(OCT2)
        self.assertEqual((check.status, check.timing_amount, check.opening_gap), ('pending', 0, -1000))
        pre.write({'transaction_type': T_ESCROW_ADD, 'amount': 278080, 'currency_id': self.env.ref('base.USD').id})
        check = self.check(OCT2)
        self.assertEqual((check.status, check.timing_amount, check.unprocessed_count), ('pending', 0, 1))

    def test_multiple_pre_start_lines_do_not_explain_one_payment(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn)
        pre = self.make_tx(T_ESCROW_ADD, 278080, ts=1790873998, order_sn=self.sn, pre_start=True)
        pre |= self.make_tx(T_ESCROW_ADD, 278080, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.init_opening(0)
        self.manual_entry(OCT2, -278080)  # Even a zero net movement cannot validate the pair.
        check = self.check(OCT2)
        self.assertEqual((check.status, check.timing_amount, check.unprocessed_count), ('pending', 0, 2))
        self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), pre)
        self.assertEqual(self.check(OCT2 + timedelta(days=1)).unprocessed_count, 2)

    def _manual_adjustment_after_start(self, amount):
        """A later escrow adjustment on the order, handled manually by the accountant."""
        tx = self.make_tx(T_ESCROW_MINUS, amount, ts=1790874000 + 7200, order_sn=self.sn, balance=amount)
        tx.sudo().write({'state': 'skipped', 'skip_reason': 'manual'})
        self.manual_entry(OCT2, amount)
        return tx

    def test_later_adjustment_does_not_break_an_exact_pre_start_pair(self):
        self._stored_pre_start_match()
        self._manual_adjustment_after_start(-5000)
        check = self.check(OCT2)
        self.assertEqual((check.status, check.residual, check.unprocessed_count), ('ok', 0, 0))

    def test_later_adjustment_keeps_an_inexact_pre_start_pair_in_review(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn)
        pre = self.make_tx(T_ESCROW_ADD, 200000, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.init_opening(0)
        self._manual_adjustment_after_start(-5000)
        check = self.check(OCT2)
        self.assertEqual((check.status, check.unprocessed_count), ('pending', 1))
        self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), pre)

    def test_reopened_adjustment_recomputes_original_payment_day(self):
        pre = self._stored_pre_start_match()
        tx = self.make_tx(T_ESCROW_MINUS, -5000, ts=1790874000 + 3 * 86400, order_sn=self.sn, balance=-5000)
        self.assertGreater(tx.local_date, OCT2)
        move = self.manual_entry(tx.local_date, -5000)
        tx.sudo().write({'state': 'to_review'})
        tx.with_user(self.accountant).action_mark_manual('Handled', move)
        store = self.shopee_store
        with patch.object(fields.Datetime, 'now', return_value=datetime(2026, 10, 10)):
            store._shopee_wallet_recompute()
            check = self.env['omni.shopee.wallet.balance.check'].search([
                ('store_id', '=', store.id), ('date', '=', OCT2)])
            self.assertEqual(check.status, 'ok')
            marks = self.env['omni.shopee.wallet.dirty.date']
            payment_day = [('store_id', '=', store.id), ('date', '=', OCT2)]
            tx.with_user(self.manager).action_reopen()
            self.assertTrue(marks.search_count(payment_day))
            store._shopee_wallet_recompute()
            self.assertEqual((check.status, check.unprocessed_count), ('pending', 1))
            self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), pre)
            tx.sudo().write({'state': 'to_review'})
            self.assertFalse(marks.search_count(payment_day))
            tx.with_user(self.accountant).action_mark_manual('Verified again', move)
            self.assertTrue(marks.search_count(payment_day))
            store._shopee_wallet_recompute()
            self.assertEqual((check.status, check.unprocessed_count, check.residual), ('ok', 0, 0))
            self.assertFalse(self.Tx.search(check.action_open_unprocessed()['domain']))

    def _stored_pre_start_match(self):
        self.shopee_store.shopee_wallet_start_date = OCT2
        self.settle_escrow(self.sn)
        pre = self.make_tx(T_ESCROW_ADD, 278080, ts=1790873999, order_sn=self.sn, pre_start=True)
        self.init_opening(0)
        self.assertEqual(self.check(OCT2).status, 'ok')
        self.assertEqual(self.check(OCT2 + timedelta(days=1)).status, 'ok')
        return pre

    def _assert_payment_rechecked(self, pre):
        store = self.shopee_store
        marks = self.env['omni.shopee.wallet.dirty.date'].search([('store_id', '=', store.id)])
        self.assertEqual(min(marks.mapped('date'), default=None), OCT2)
        with patch.object(fields.Datetime, 'now', return_value=datetime(2026, 10, 5)):
            store._shopee_wallet_recompute()
        checks = self.env['omni.shopee.wallet.balance.check'].search([
            ('store_id', '=', store.id), ('date', 'in', [OCT2, OCT2 + timedelta(days=1)])])
        self.assertEqual(len(checks), 2)
        for check in checks:
            self.assertEqual((check.status, check.residual, check.unprocessed_count), ('pending', -278080, 1))
            self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), pre)

    def test_upgrade_rechecks_pre_start_match(self):
        pre = self._stored_pre_start_match()
        pre.amount = 200000  # Legacy checks credited the full payment despite this amount.
        self.env['omni.shopee.wallet.dirty.date'].search([]).unlink()
        self.env.flush_all()
        path = Path(__file__).resolve().parents[1] / 'migrations' / '20.0.1.0.6' / 'post-timing-pairs.py'
        spec = importlib.util.spec_from_file_location('wallet_post_timing_pairs', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, '20.0.1.0.5')
        self._assert_payment_rechecked(pre)

    def test_late_escrow_rechecks_pre_start_match(self):
        pre = self._stored_pre_start_match()
        self.env['omni.shopee.wallet.dirty.date'].search([]).unlink()
        self.make_tx(T_ESCROW_ADD, 278080, ts=1791133200, order_sn=self.sn, balance=278080)
        self._assert_payment_rechecked(pre)

    def test_other_company_lines_on_a_shared_account_are_ignored(self):
        self.init_opening(0)
        company_b = self.company_b
        account = self.wallet.default_account_id
        account.write({'account_type': 'asset_current', 'company_ids': [Command.link(company_b.id)]})
        other = self.env['account.account'].create({
            'name': 'B other', 'code': 'SPBOT1', 'account_type': 'expense',
            'company_ids': [Command.set(company_b.ids)]})
        journal_b = self.env['account.journal'].create({
            'name': 'Misc B', 'type': 'general', 'code': 'SPMB1', 'company_id': company_b.id})
        move = self.env['account.move'].with_company(company_b).create({
            'move_type': 'entry', 'journal_id': journal_b.id, 'date': OCT2,
            'line_ids': [Command.create({'account_id': account.id, 'balance': 999, 'name': 'B'}),
                         Command.create({'account_id': other.id, 'balance': -999, 'name': 'B'})]})
        move.action_post()
        check = self.check(OCT2)
        self.assertEqual((check.journal_movement, check.opening_gap, check.status), (0, 0, 'ok'))

    def test_dirty_old_day_recomputes_all_later_days(self):
        self.enable_sync()
        self.init_opening(0)
        store = self.shopee_store
        today = store._shopee_local_date(fields.Datetime.now())
        Check = self.env['omni.shopee.wallet.balance.check']
        Check._recompute(store, date(2026, 9, 1), today)
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        Dirty.search([]).unlink()
        self.manual_entry(date(2026, 9, 10), 50)          # posting marks 10 September dirty
        self.assertTrue(Dirty.search([('date', '=', date(2026, 9, 10))]))
        store._shopee_wallet_recompute()
        for day in (date(2026, 9, 10), date(2026, 9, 25), today):
            check = Check.search([('store_id', '=', store.id), ('date', '=', day)])
            self.assertEqual((check.journal_movement, check.status), (50, 'mismatch'), day)
        self.assertEqual(Check.search([('store_id', '=', store.id), ('date', '=', date(2026, 9, 9))]
                                      ).journal_movement, 0)
        self.assertFalse(Dirty.search([]))

    def test_draft_and_post_mark_dirty(self):
        self.enable_sync()
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        move = self.manual_entry(date(2026, 9, 12), 10)
        Dirty.search([]).unlink()
        move.button_draft()
        self.assertEqual(Dirty.search([]).mapped('date'), [date(2026, 9, 12)])
        move.date = date(2026, 9, 14)
        move.action_post()
        self.assertIn(date(2026, 9, 14), Dirty.search([]).mapped('date'))

    def test_direct_state_write_and_cancel_mark_dirty_once(self):
        self.enable_sync()
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        move = self.manual_entry(date(2026, 9, 12), 10)
        Dirty.search([]).unlink()
        move.with_user(self.accountant).write({'state': 'draft'})
        self.assertEqual(Dirty.search([]).mapped('date'), [date(2026, 9, 12)])
        move.action_post()
        Dirty.search([]).unlink()
        move.button_cancel()
        self.assertEqual(Dirty.search([]).mapped('date'), [date(2026, 9, 12)])

    def test_direct_write_to_posted_marks_the_day_dirty_once(self):
        """SA7-M2 / FC6-04: ``write({'state': 'posted'})`` on a draft entry with wallet lines reaches the ledger
        without ``_post``; it must mark the day, and ``_post`` (itself a write of the state) marks it only once."""
        self.enable_sync()
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        draft = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'date': date(2026, 9, 12),
            'line_ids': [Command.create({'account_id': self.wallet.default_account_id.id, 'balance': 10,
                                         'name': 'manual'}),
                         Command.create({'account_id': self.adjust.id, 'balance': -10, 'name': 'manual'})]})
        Dirty.search([]).unlink()
        self.assertEqual(draft.state, 'draft')
        draft.write({'state': 'posted'})
        self.assertEqual((draft.state, Dirty.search([]).mapped('date')), ('posted', [date(2026, 9, 12)]))
        Dirty.search([]).unlink()
        draft.write({'state': 'posted'})                       # already posted: nothing entered the ledger
        self.assertFalse(Dirty.search([]))
        other = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'date': date(2026, 9, 13),
            'line_ids': [Command.create({'account_id': self.wallet.default_account_id.id, 'balance': 5,
                                         'name': 'manual'}),
                         Command.create({'account_id': self.adjust.id, 'balance': -5, 'name': 'manual'})]})
        other.action_post()
        self.assertEqual(Dirty.search([('date', '=', date(2026, 9, 13))]).mapped('date'), [date(2026, 9, 13)])

    def test_marks_added_while_computing_are_kept(self):
        self.init_opening(0)
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        Dirty.search([]).unlink()
        Check = type(self.env['omni.shopee.wallet.balance.check'])
        original = Check._recompute

        def recompute_and_mark(model, store, date_from, date_to):
            result = original(model, store, date_from, date_to)
            Dirty.create({'store_id': store.id, 'date': OCT1})
            return result

        with patch.object(Check, '_recompute', autospec=True, side_effect=recompute_and_mark):
            self.shopee_store._shopee_wallet_recompute()
        self.assertEqual(Dirty.search([]).mapped('date'), [OCT1])

    def test_orphan_payment_pending_until_synced_then_mismatch(self):
        self.init_opening(0)
        _order, escrow = self.settle_escrow(self.sn)
        self.wallet_state.last_create_time = escrow.release_time - timedelta(hours=1)
        check = self.check(OCT2)
        self.assertEqual((check.status, check.unprocessed_count), ('pending', 1))
        self.wallet_state.last_create_time = escrow.release_time + timedelta(hours=1)
        check = self.check(OCT2)
        self.assertEqual((check.status, check.orphan_payment_count), ('mismatch', 1))

    def test_orphan_action_excludes_orders_with_wallet_lines_without_an_orm_scan(self):
        self.init_opening(0)
        _order, orphan = self.settle_escrow(self.sn)
        check = self.check(OCT2).with_user(self.accountant)
        with patch.object(type(orphan), 'search', side_effect=AssertionError('Escrow ORM scan')):
            self.assertEqual(check.action_open_orphans()['domain'], [('id', 'in', orphan.ids)])
        self.make_tx(T_ESCROW_ADD, 1, order_sn=self.sn)
        self.assertEqual(check.action_open_orphans()['domain'], [('id', 'in', [])])
        foreign = check.with_user(self.accountant_b).with_context(allowed_company_ids=self.company_b.ids)
        with self.assertRaises(AccessError):
            foreign.action_open_orphans()

    def test_timing_warning(self):
        self.settle_escrow(self.sn)                              # payment 2 October
        tx = self.make_tx(T_ESCROW_ADD, 278080, ts=1790916131 + 4 * 86400, order_sn=self.sn)    # 6 October
        tx._process_one()
        self.assertEqual(tx.state, 'matched')
        self.assertTrue(tx.timing_warning)

    def test_timing_pairs_skip_same_day_pairs(self):
        self.init_opening(0)
        self.settle_escrow(self.sn)                              # payment 2 October
        same_day_tx = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)           # 2 October
        same_day_tx._process_one()
        self.assertEqual((same_day_tx.state, same_day_tx.local_date, same_day_tx.payment_id.date),
                         ('matched', OCT2, OCT2))
        sn2 = self.escrow_alias(90530)
        self.settle_escrow(sn2, release_time=datetime(2026, 10, 2, 17, 0, 0))        # 00:00 local 3 October
        next_day_tx = self.make_tx(T_ESCROW_ADD, 90530, order_sn=sn2)                # 2 October
        next_day_tx._process_one()
        self.assertEqual((next_day_tx.state, next_day_tx.local_date, next_day_tx.payment_id.date),
                         ('matched', OCT2, date(2026, 10, 3)))
        pairs = self.env['omni.shopee.wallet.balance.check']._timing_pairs(self.shopee_store)
        self.assertEqual([pair[0] for pair in pairs], [next_day_tx.id])

    def test_wallet_link_columns_are_indexed(self):
        targets = [
            ('omni_shopee_wallet_transaction', 'payment_id'),
            ('omni_shopee_wallet_transaction', 'manual_move_id'),
            ('omni_shopee_wallet_booking', 'payment_id'),
            ('omni_shopee_wallet_booking', 'move_id'),
        ]
        for table, column in targets:
            with self.subTest(table=table, column=column):
                self.env.cr.execute(
                    'SELECT 1 FROM pg_indexes WHERE tablename = %s AND indexdef LIKE %s',
                    [table, '%(' + column + ')%'])
                self.assertTrue(self.env.cr.fetchone(), f'Expected index on {table}.{column}')

    def test_balance_check_readable_without_omnichannel_group(self):
        """A pure accountant reads the checks of its own company, with the store label, and none of another."""
        Check = self.env['omni.shopee.wallet.balance.check']
        vals = {'currency_id': self.vnd.id, 'date': OCT2, 'status': 'ok'}
        own = Check.sudo().create({**vals, 'store_id': self.shopee_store.id})
        foreign = Check.sudo().create({**vals, 'store_id': self.foreign_store.id})
        self.assertEqual(Check.sudo().search_count([('id', 'in', (own | foreign).ids)]), 2)
        visible = Check.with_user(self.accountant).search([('id', 'in', (own | foreign).ids)])
        self.assertEqual(visible, own)
        self.assertEqual(visible.store_name, f'{self.shopee_store.name} (#{self.shopee_store.id})')
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        with self.assertRaises(AccessError):
            foreign.with_user(self.accountant).read(['status'])
        with self.assertRaises(AccessError):                     # read-only for accountants
            own.with_user(self.accountant).write({'status': 'mismatch'})
        with self.assertRaises(AccessError):
            Check.with_user(self.manager).create({**vals, 'store_id': self.shopee_store.id, 'date': OCT1})

    def test_move_enters_ledger_through_unrelated_journal_is_not_marked(self):
        """A posting on an account no wallet journal uses leaves the worklist alone."""
        self.enable_sync()
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        Dirty.search([]).unlink()
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.bank.id, 'date': OCT1,
            'line_ids': [Command.create({'account_id': self.bank.default_account_id.id, 'balance': 1, 'name': 'x'}),
                         Command.create({'account_id': self.adjust.id, 'balance': -1, 'name': 'x'})]})
        move.write({'state': 'posted'})
        self.assertFalse(Dirty.search([]))

    def test_reopening_and_closing_adjustment_recomputes_pre_start_payment_day(self):
        """Reopening or closing a later escrow adjustment line queues the original pre-start payment day."""
        self.shopee_store.shopee_wallet_start_date = OCT1
        self.init_opening(1000)
        self.settle_escrow(self.sn)
        pre_ts = int(datetime(2026, 9, 30, 10, 0, tzinfo=timezone.utc).timestamp())
        pre = self.make_tx(T_ESCROW_ADD, 278080, ts=pre_ts, order_sn=self.sn, pre_start=True, balance=1000)
        adj_ts = int(datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc).timestamp())
        adj = self.make_tx(T_ESCROW_MINUS, -5000, ts=adj_ts, order_sn=self.sn, balance=1000)
        adj._to_review('other', 'initial review')
        adj.with_user(self.accountant).action_mark_manual('already adjusted')
        self.env['omni.shopee.wallet.dirty.date'].sudo().search([('store_id', '=', self.shopee_store.id)]).unlink()

        Check = self.env['omni.shopee.wallet.balance.check']
        Check._recompute(self.shopee_store, OCT1, date(2026, 10, 5))
        oct2_check = Check.search([('store_id', '=', self.shopee_store.id), ('date', '=', OCT2)])
        self.assertEqual((oct2_check.status, oct2_check.unprocessed_count), ('ok', 0))

        # Reopen the adjustment on a much later cron day: OCT2 must be recomputed to pending with 1 waiting item.
        adj.with_user(self.manager).action_reopen()
        with patch.object(fields.Datetime, 'now', return_value=datetime(2026, 10, 9, 5, 0)):
            self.shopee_store._shopee_wallet_recompute()
        oct2_check = Check.search([('store_id', '=', self.shopee_store.id), ('date', '=', OCT2)])
        self.assertEqual((oct2_check.status, oct2_check.unprocessed_count), ('pending', 1))
        unprocessed = self.Tx.search(oct2_check.action_open_unprocessed()['domain'])
        self.assertIn(pre, unprocessed)

        # Close the adjustment again: cron on OCT9 must also recompute OCT2 back to ok.
        adj._to_review('other', 'review again')
        adj.with_user(self.accountant).action_mark_manual('handled again')
        with patch.object(fields.Datetime, 'now', return_value=datetime(2026, 10, 9, 6, 0)):
            self.shopee_store._shopee_wallet_recompute()
        oct2_check = Check.search([('store_id', '=', self.shopee_store.id), ('date', '=', OCT2)])
        self.assertEqual((oct2_check.status, oct2_check.unprocessed_count), ('ok', 0))


class TestWalletBalanceVnd(ShopeeWalletCase):
    """The real VND wallet: a VND journal in a non-VND company sums ``amount_currency``."""

    company_currency_xmlid = 'base.USD'

    def test_amount_currency_when_journal_currency_differs(self):
        vnd = self.env.ref('base.VND')
        self.assertNotEqual(self.company.currency_id, vnd)
        self.wallet.currency_id = vnd
        self.init_opening(0)
        tx = self.make_tx(T_FSF, -41300, balance=-41300)
        tx._process_one()
        self.assertEqual((tx.state, tx.currency_id), ('booked', vnd))
        Check = self.env['omni.shopee.wallet.balance.check']
        Check._recompute(self.shopee_store, OCT2, OCT2)
        check = Check.search([('store_id', '=', self.shopee_store.id), ('date', '=', OCT2)])
        self.assertEqual((check.journal_movement, check.status), (-41300, 'ok'))

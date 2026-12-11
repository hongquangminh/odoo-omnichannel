# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught,invalid-name
"""Phase 9.5c: a hold starts its own recovery (spec 2026-10-14, rev.9)."""
from datetime import date
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tools import mute_logger
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const
from .import_reliability_common import DAY, NOW, ImportCase

JOB = '_shopee_recovery_step'
HOLD_MODEL = 'omni.shopee.import.hold'
HOLD_LOGGER = 'odoo.addons.omni_shopee.models.omni_shopee_import_hold'


class TestImportAutoRecovery(ImportCase):
    """A dense READY_TO_SHIP second in the middle of the run, like TestImportRecovery, but nobody opens the wizard."""

    AUTO_RECOVERY = True
    DENSE = NOW - 50

    def setUp(self):
        super().setUp()
        self.set_resume(NOW - 100)
        for ts in (NOW - 90, NOW - 80, NOW - 70):
            self.fake.add(f'OLD{ts}', ts)
        for i in range(150):
            self.fake.add(f'D{i:03d}', self.DENSE, status='READY_TO_SHIP', create_time=NOW - 5 * DAY - i)
        self.L = date(2026, 1, 1)
        self.integration.sudo().write({'shopee_orders_since': self.L, 'shopee_order_history_floor': self.L})

    # -- helpers ------------------------------------------------------------------------------------------
    def held_run(self):
        self.run_import_held()
        hold = self.env[HOLD_MODEL].search([('store_id', '=', self.integration.id)])
        self.assertEqual(hold.state, 'held')
        return hold

    def pending_jobs(self):
        return self.env['queue.job'].search([('method_name', '=', JOB), ('state', '=', 'pending')], order='id')

    def drain_recovery(self, limit=500):
        for _n in range(limit):
            job = self.pending_jobs()[:1]
            if not job:
                return
            with self.env.cr.savepoint():
                self.perform(job)
        self.fail('recovery does not end')

    def todos(self, summary):
        return self.env['mail.activity'].search([
            ('res_model', '=', 'omni.store'), ('res_id', '=', self.integration.id),
            ('summary', '=', self.env._(summary))])

    # -- tests --------------------------------------------------------------------------------------------
    def test_hold_starts_its_recovery_without_the_wizard(self):
        hold = self.held_run()
        line = hold.line_ids
        self.assertTrue(line.recovery_pass_id)
        self.assertTrue(line.recovery_chain_id)
        self.assertEqual(len(self.pending_jobs()), 1)

    def test_recovery_started_by_the_hold_releases_the_resume_date(self):
        resume = self.resume_ts()
        hold = self.held_run()
        self.assertEqual(self.resume_ts(), resume)
        self.drain_recovery()
        hold.invalidate_recordset()
        self.assertEqual(hold.state, 'resolved', hold.line_ids.mapped('blocking_reason'))
        self.assertGreater(self.resume_ts(), resume)
        self.clock = NOW + 600
        self.run_import()
        self.assert_all_received()

    def test_automatic_recovery_finishes_under_configured_sync_bot(self):
        bot = self.user_a
        self.env['ir.config_parameter'].set_int('omni_core.shopee_sync_user_id', bot.id)
        self.assertFalse(bot.has_group('omni_core.group_omni_manager'))
        resume = self.resume_ts()

        self.assertTrue(self.integration._omni_receive_orders_start(sync_user=bot))
        with self.assertLogs(
            'odoo.addons.omni_shopee.models.omni_store_import_run', level='ERROR',
        ) as logs:
            self.drain()
        self.assertTrue(any('run.held' in line for line in logs.output), logs.output)
        hold = self.env[HOLD_MODEL].search([('store_id', '=', self.integration.id)])
        self.assertEqual(hold.state, 'held')
        self.assertEqual(self.pending_jobs().user_id, bot)

        self.drain_recovery()
        self.assertEqual(hold.state, 'resolved', hold.line_ids.mapped('blocking_reason'))
        self.assertGreater(self.resume_ts(), resume)
        self.assertEqual(hold.line_ids.write_uid, bot)

    @mute_logger('odoo.addons.omni_shopee.models.omni_store_import_run')
    def test_marking_the_same_hold_twice_starts_one_chain(self):
        hold = self.held_run()
        chain = hold.line_ids.recovery_chain_id
        hold._shopee_mark_held()
        self.assertEqual(hold.line_ids.recovery_chain_id, chain)
        self.assertEqual(len(self.pending_jobs()), 1)

    def test_a_start_that_fails_keeps_the_hold_and_the_todo(self):
        line_cls = type(self.env['omni.shopee.import.hold.line'])
        with patch.object(line_cls, '_shopee_recovery_start', side_effect=ValueError('boom')), \
                self.assertLogs(HOLD_LOGGER, level='WARNING') as logs:
            hold = self.held_run()
        self.assertTrue(any('boom' in line for line in logs.output), logs.output)
        self.assertEqual(hold.state, 'held')
        self.assertTrue(self.todos(const.HOLD_ACTIVITY_SUMMARY))
        self.assertFalse(hold.line_ids.recovery_pass_id)
        self.assertFalse(self.pending_jobs())

    def test_recovery_start_raising_retryable_job_error_propagates(self):
        """Item 3: recovery start raising an OCA RetryableJobError(seconds=...) propagates as the same object."""
        line_cls = type(self.env['omni.shopee.import.hold.line'])
        sentinel_error = RetryableJobError('transient rate limit', seconds=45)
        with patch.object(line_cls, '_shopee_recovery_start', side_effect=sentinel_error):
            with self.assertRaises(RetryableJobError) as cm:
                self.held_run()
            self.assertIs(cm.exception, sentinel_error)
            self.assertEqual(cm.exception.seconds, 45)

    def test_unprovable_scope_stays_held_with_a_technical_todo(self):
        self.integration.sudo().shopee_order_history_floor = date(2026, 6, 1)      # later than L: nothing proves it
        hold = self.held_run()
        self.drain_recovery()
        hold.invalidate_recordset()
        self.assertEqual(hold.state, 'held')
        self.assertEqual(hold.line_ids.state, 'open')
        self.assertTrue(self.todos(const.HOLD_TECH_ACTIVITY_SUMMARY))
        self.assertFalse(self.pending_jobs())              # no second attempt by itself

    def test_the_warning_todo_says_recovery_started_by_itself(self):
        self.held_run()
        note = self.todos(const.HOLD_ACTIVITY_SUMMARY).note
        self.assertIn('Recovery started automatically', note)
        # a recovery job that fails for good leaves no technical to-do: the operator must still look
        self.assertIn('checkpoint is still held after a few hours', note)

    def test_continue_on_the_wizard_while_the_automatic_chain_waits(self):
        """The production path: the line already has a pass when someone presses "Tiếp tục" (with pasted codes).
        The automatic chain's queued step is refused; the wizard's chain resolves the hold."""
        hold = self.held_run()
        auto_job = self.pending_jobs()
        self.env['omni.shopee.dense.window.resolve'].create(
            {'hold_id': hold.id, 'pasted_order_sns': 'D003'}).action_start()
        with self.assertRaises(UserError):
            self.perform(auto_job)
        self.drain_recovery()
        hold.invalidate_recordset()
        self.assertEqual(hold.state, 'resolved', hold.line_ids.mapped('blocking_reason'))
        self.assertTrue(hold.line_ids.candidate_ids.filtered(lambda c: c.order_sn == 'D003').from_pasted)

    def test_the_warning_todo_closes_when_the_hold_is_resolved(self):
        hold = self.held_run()
        self.assertTrue(self.todos(const.HOLD_ACTIVITY_SUMMARY))
        self.drain_recovery()
        hold.invalidate_recordset()
        self.assertEqual(hold.state, 'resolved')
        self.assertFalse(self.todos(const.HOLD_ACTIVITY_SUMMARY))

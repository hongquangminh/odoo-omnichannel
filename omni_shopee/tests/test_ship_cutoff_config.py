# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase


class TestShipCutoffConfig(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Cutoff Config',
            'channel': 'shopee',
            'state': 'active',
        })
        self.integration.orders_cut_off_datetime = False
        self.now = fields.Datetime.now()

    def test_both_cutoffs_refused(self):
        self.integration.orders_cut_off_datetime = '2026-01-01 00:00:00'
        with self.assertRaises(ValidationError):
            self.integration.shopee_ship_cutoff_datetime = '2026-11-30 17:00:00'

    def test_import_cannot_be_enabled_before_the_cutoff(self):
        self.integration.shopee_ship_cutoff_datetime = self.now + timedelta(days=1)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.integration.import_enabled = True
        self.assertFalse(self.integration.receive_orders_cron_id.active)

    def test_future_cutoff_refused_while_importing(self):
        self.integration.import_enabled = True
        with self.assertRaises(ValidationError):
            self.integration.shopee_ship_cutoff_datetime = self.now + timedelta(days=1)

    def test_past_cutoff_allows_import(self):
        self.integration.shopee_ship_cutoff_datetime = self.now - timedelta(minutes=1)
        self.integration.import_enabled = True
        self.assertTrue(self.integration.is_order_import_enabled)

    def test_gate(self):
        self.integration._shopee_ship_cutoff_gate()  # no cut-off: nothing to block
        self.integration.shopee_ship_cutoff_datetime = self.now + timedelta(hours=1)
        self.assertTrue(self.integration._shopee_before_ship_cutoff())
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_gate()
        self.integration.shopee_ship_cutoff_datetime = self.now - timedelta(seconds=1)
        self.integration._shopee_ship_cutoff_gate()

    def test_cutoff_ts(self):
        with self.assertRaises(UserError):
            self.integration._shopee_cutoff_ts()
        self.integration.shopee_ship_cutoff_datetime = '2026-11-30 17:00:00'
        self.assertEqual(self.integration._shopee_cutoff_ts(), 1796058000)  # 2026-12-01 00:00 ICT
        cutoff = fields.Datetime.to_string(self.integration.shopee_ship_cutoff_datetime)
        self.assertEqual(self.integration._shopee_cutoff_ts(cutoff), self.integration._shopee_cutoff_ts())

    def test_native_import_enabled_toggle_refused_before_cutoff(self):
        self.integration.shopee_ship_cutoff_datetime = self.now + timedelta(days=1)
        with self.assertRaises(ValidationError):
            self.integration.write({'import_enabled': True})

    def test_create_store_with_import_enabled_refused_before_cutoff(self):
        with self.assertRaises(ValidationError):
            self.env['omni.store'].create({
                'name': 'Future Cutoff Store',
                'channel': 'shopee',
                'shopee_ship_cutoff_datetime': self.now + timedelta(days=1),
                'import_enabled': True,
            })

    def test_cutoff_change_is_tracked(self):
        self.env.cr.precommit.run()  # settle the creation-time tracking data of setUp
        for days in (2, 1):
            self.integration.shopee_ship_cutoff_datetime = self.now - timedelta(days=days)
            self.env.cr.precommit.run()  # mail tracking values are written at pre-commit
        tracked = self.env['mail.tracking.value'].search([
            ('mail_message_id.model', '=', 'omni.store'),
            ('mail_message_id.res_id', '=', self.integration.id),
            ('field_id.name', '=', 'shopee_ship_cutoff_datetime'),
        ])
        # one entry per change, so the cut-off can be audited after go-live
        self.assertEqual(len(tracked), 2, tracked.read(['old_value_datetime', 'new_value_datetime']))

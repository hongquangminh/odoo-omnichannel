# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
"""Tests for omnichannel status-driven order processing, workflow execution, and error handling."""
from datetime import timedelta
from unittest.mock import patch

import psycopg2.errors
import requests
from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.orm.utils import SUPERUSER_ID
from odoo.tests.common import tagged

from ..exceptions import OmniError, RetryableJobError, format_safe_error
from .common import FakeOmniAdapter, OmniCase


@tagged("post_install", "-at_install")
class TestOmniOrderState(OmniCase):
    """Test suite for omni.order.state configuration and sale.order status workflow transitions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager_a.group_ids = [Command.link(cls.env.ref(group).id) for group in (
            "sales_team.group_sale_manager", "stock.group_stock_manager",
        )]
        cls.invoice_journal = cls.env["account.journal"].search([
            ("type", "=", "sale"),
            ("company_id", "=", cls.company.id),
        ], limit=1)
        if not cls.invoice_journal:
            cls.invoice_journal = cls.env["account.journal"].create({
                "name": "Omnichannel Sales Journal",
                "code": "OSJ1",
                "type": "sale",
                "company_id": cls.company.id,
            })

        cls.partner = cls.env["res.partner"].create({
            "name": "State Workflow Customer",
            "company_id": cls.company.id,
        })
        cls.product = cls.env["product.product"].create({
            "name": "Workflow Storable Product",
            "type": "consu",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })

    def setUp(self):
        super().setUp()
        self.order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "omni_store_id": self.store.id,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": self.product.id,
                "product_uom_qty": 2.0,
                "price_unit": 50.0,
                "tax_ids": [Command.clear()],
            })],
        })

    def _create_state(self, code: str, **kwargs):
        vals = {
            "store_id": self.store.id,
            "code": code,
            "name": f"Workflow {code}",
            **kwargs,
        }
        return self.env["omni.order.state"].create(vals)

    def _import_invoice_fixture(self, code):
        self.store.import_enabled = True
        self.store.fallback_product_id = self.product
        self._create_state(
            "READY_TO_INVOICE",
            confirm_order=True,
            validate_picking=True,
            create_invoice=True,
            validate_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )
        payload = {
            "id": code,
            "customer": {"id": "test-buyer", "name": "Import Invoice Customer"},
            "status": "READY_TO_INVOICE",
            "delivery": {"carrier": "New Import Carrier", "amount": 5.0},
            "lines": [{"id": "line", "name": "Test item", "qty": 1.0, "price_unit": 50.0}],
        }
        FakeOmniAdapter.shared_orders.append(payload)

    def _assert_import_invoice_posted(self, code, sync_user):
        self.perform_jobs()
        record = self.env["omni.input.record"].search([
            ("store_id", "=", self.store.id), ("name", "=", code),
        ])
        self.assertEqual(len(record), 1)
        self.assertEqual(record.company_id, self.store.company_id)
        order = record.order_id
        self.assertFalse(order.omni_state_error, order.omni_state_error)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.picking_ids.mapped("state"), ["done"])
        self.assertEqual(order.create_uid, sync_user)
        self.assertEqual(order.carrier_id.name, "New Import Carrier")
        self.assertEqual(order.carrier_id.company_id, self.store.company_id)
        invoice = order.invoice_ids
        self.assertEqual(invoice.mapped("state"), ["posted"])
        self.assertEqual(invoice.create_uid, sync_user)
        self.assertEqual(invoice.write_uid, sync_user)

    def test_manual_import_posts_invoice_for_operations_user(self):
        """Run the queued import as the cron user and post a real invoice."""
        self._import_invoice_fixture("MANUAL-INVOICE")
        sync_user = self.store.receive_orders_cron_id.user_id
        self.assertFalse(self.manager_a.has_group("account.group_account_invoice"))

        self.store.with_user(self.manager_a).action_omni_import_orders_now()

        self._assert_import_invoice_posted("MANUAL-INVOICE", sync_user)

    def test_operations_user_cannot_post_invoice_directly(self):
        """Keep the invoice posting ACL for direct accounting operations."""
        self.order.action_confirm()
        invoice = self.order._create_invoices()
        with self.assertRaises(AccessError):
            invoice.with_user(self.manager_a).action_post()
        self.assertEqual(invoice.state, "draft")

    def test_scheduled_import_posts_invoice(self):
        """Run the scheduled import through the existing queue entrypoint."""
        self.store.user_id = self.manager_a
        self._import_invoice_fixture("CRON-INVOICE")
        sync_user = self.store.receive_orders_cron_id.user_id
        self.assertNotEqual(sync_user.id, SUPERUSER_ID)
        self.assertFalse(sync_user.has_group("base.group_system"))
        self.assertFalse(sync_user.has_group("omni_core.group_omni_manager"))
        self.assertFalse(sync_user.has_group("account.group_account_manager"))
        for group in (
            "omni_core.group_omni_user",
            "sales_team.group_sale_salesman",
            "stock.group_stock_user",
            "account.group_account_invoice",
        ):
            self.assertTrue(sync_user.has_group(group), group)

        start = type(self.store)._omni_receive_orders_start

        def assert_cron_user(store):
            self.assertEqual(store.env.user, sync_user)
            self.assertFalse(store.env.su)
            return start(store)

        cron_action = self.store.receive_orders_cron_id.ir_actions_server_id
        with patch.object(type(self.store), "_omni_receive_orders_start", assert_cron_user):
            cron_action.with_user(sync_user).run()
        self._assert_import_invoice_posted("CRON-INVOICE", sync_user)
        order = self.env["sale.order"].search([("omni_external_ref", "=", "CRON-INVOICE")])
        self.assertEqual(order.user_id, self.manager_a)

    def test_webhook_order_enqueue_posts_invoice_once(self):
        """Replay an order notification and post one invoice."""
        self._import_invoice_fixture("PUSH-INVOICE")
        sync_user = self.store.receive_orders_cron_id.user_id
        store = self.store.with_user(sync_user)
        for _attempt in range(2):
            store._omni_import_order_if_eligible("PUSH-INVOICE", "READY_TO_INVOICE")
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{store.id}-PUSH-INVOICE"),
        ])
        self.assertEqual(len(jobs), 1)
        self._assert_import_invoice_posted("PUSH-INVOICE", sync_user)

    def test_older_and_equal_conflicting_events_do_not_cancel(self):
        """Keep the confirmation when a competing cancellation has an older or equal time."""
        self._create_state("READY", confirm_order=True)
        self._create_state("CANCELLED", cancel_order=True)
        newer = fields.Datetime.add(self.order.date_order, days=1)
        self.assertTrue(self.order._omni_set_status("READY", newer))
        self.assertTrue(self.order._omni_set_status("CANCELLED", self.order.date_order))
        self.assertTrue(self.order._omni_set_status("CANCELLED", newer))
        self.assertEqual(self.order.state, "sale")
        self.assertTrue(self.order.picking_ids)
        self.assertNotIn("cancel", self.order.picking_ids.mapped("state"))
        self.assertEqual(self.order.omni_status_code, "READY")
        self.assertEqual(self.order.omni_status_time, newer)

    def test_duplicate_status_does_not_reapply_workflow(self):
        """A replay of a successful event must acknowledge without rerunning its steps."""
        self._create_state("READY", confirm_order=True)
        timestamp = self.order.date_order
        self.assertTrue(self.order._omni_set_status("READY", timestamp))
        with patch.object(type(self.order), "_omni_apply_status", return_value=True) as apply:
            self.assertTrue(self.order._omni_set_status("READY", timestamp))
        apply.assert_not_called()

    def test_untimed_status_only_applies_before_a_dated_event(self):
        """Allow an undated first event and keep the watermark once it is established."""
        self._create_state("READY", confirm_order=True)
        self.assertTrue(self.order._omni_set_status("READY"))
        self.assertEqual(self.order.omni_status_applied_code, "READY")
        timestamp = fields.Datetime.add(self.order.date_order, days=1)
        self.assertTrue(self.order._omni_set_status("READY", timestamp))
        self.assertTrue(self.order._omni_set_status("CANCELLED"))
        self.assertEqual(self.order.omni_status_code, "READY")
        self.assertEqual(self.order.omni_status_time, timestamp)

    def test_unconfigured_status_returns_true_and_noop(self):
        """A status code with no configured omni.order.state record returns True with no changes."""
        res = self.order._omni_set_status("UNCONFIGURED_STATUS", None)
        self.assertTrue(res)
        self.assertEqual(self.order.omni_status_code, "UNCONFIGURED_STATUS")
        self.assertFalse(self.order.omni_status_applied_code)
        self.assertFalse(self.order.omni_state_ids)
        self.assertFalse(self.order.omni_state_error)

    def test_create_invoice_without_journal_raises_validation_error(self):
        """Enabling create_invoice requires an invoice_journal_id matching the store's company."""
        with self.assertRaises(ValidationError):
            self.env["omni.order.state"].create({
                "store_id": self.store.id,
                "code": "INVALID_INV_NO_JOURNAL",
                "name": "No Journal State",
                "create_invoice": True,
            })

        journal_company_b = self.env["account.journal"].create({
            "name": "Company B Journal",
            "code": "CBJ",
            "type": "sale",
            "company_id": self.company_b.id,
        })
        with self.assertRaises(ValidationError):
            self.env["omni.order.state"].create({
                "store_id": self.store.id,
                "code": "INVALID_INV_COMP_MISMATCH",
                "name": "Mismatch Company Journal State",
                "create_invoice": True,
                "invoice_journal_id": journal_company_b.id,
            })

    def test_business_error_in_step_returns_false_and_halts(self):
        """A business exception in a workflow step halts subsequent steps, stores error, and returns False."""
        state = self._create_state(
            "FAILING_STEP",
            confirm_order=True,
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=UserError("Stock validation failed for warehouse"),
        ):
            res = self.order._omni_set_status(state.code, None)

        self.assertFalse(res)
        self.assertIn("Stock validation failed for warehouse", self.order.omni_state_error)
        self.assertFalse(self.order.omni_status_applied_code)
        self.assertFalse(self.order.invoice_ids)
        self.assertEqual(self.order.state, "draft")

        # Verify deduplicated alert activity created on store
        alert = self.store.activity_ids.filtered(lambda a: a.omni_alert_key == f"order-status-{self.order.id}")
        self.assertTrue(alert)
        self.assertIn("Stock validation failed for warehouse", alert.note)

    def test_action_omni_retry_status_clears_error_after_fix(self):
        """Calling action_omni_retry_status reruns the missing steps and clears previous error upon success."""
        state = self._create_state("RETRY_FLOW", confirm_order=True)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=UserError("Temporary config error"),
        ):
            res_fail = self.order._omni_set_status(state.code, None)
        self.assertFalse(res_fail)
        self.assertTrue(self.order.omni_state_error)
        self.assertEqual(self.order.state, "draft")

        # Now error is resolved, trigger retry action
        res_retry = self.order.action_omni_retry_status()
        self.assertTrue(res_retry)
        self.assertFalse(self.order.omni_state_error)
        self.assertEqual(self.order.omni_status_applied_code, state.code)
        self.assertEqual(self.order.state, "sale")

    def test_event_b_after_error_on_a_records_b_and_runs_missing_steps_of_a(self):
        """When state A errors and event B arrives, B is recorded and applying B runs missing steps of A and B."""
        state_a = self._create_state("STATE_A", confirm_order=True)
        state_b = self._create_state(
            "STATE_B",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=UserError("Constraint blocked confirmation"),
        ):
            res_a = self.order._omni_set_status(state_a.code, None)
        self.assertFalse(res_a)
        self.assertEqual(self.order.omni_status_code, "STATE_A")
        self.assertFalse(self.order.omni_status_applied_code)
        self.assertTrue(self.order.omni_state_error)

        # Event B arrives
        res_b = self.order._omni_set_status(state_b.code, None)
        self.assertTrue(res_b)
        self.assertEqual(self.order.omni_status_code, "STATE_B")
        self.assertEqual(self.order.omni_status_applied_code, "STATE_B")
        self.assertFalse(self.order.omni_state_error)
        self.assertEqual(self.order.omni_state_ids, state_a | state_b)
        self.assertEqual(self.order.state, "sale")
        self.assertTrue(self.order.invoice_ids)

    def test_serialization_failure_and_retryable_error_propagate_out(self):
        """SerializationFailure and RetryableJobError must propagate out of _omni_apply_status directly."""
        state = self._create_state("TRANSIENT_STATE", confirm_order=True)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=RetryableJobError("Queue job lock retry"),
        ):
            with self.assertRaises(RetryableJobError):
                self.order._omni_set_status(state.code, None)
        self.assertFalse(self.order.omni_state_error)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=psycopg2.errors.SerializationFailure("concurrent transaction deadlock"),
        ):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                self.order._omni_set_status(state.code, None)
        self.assertFalse(self.order.omni_state_error)

    def test_requests_connection_error_converted_to_retryable_job_error(self):
        """Network connection or timeout errors during step execution in a queue job convert to RetryableJobError."""
        state = self._create_state("NET_ERR_STATE", confirm_order=True)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=requests.ConnectionError("Remote endpoint unreachable"),
        ):
            with self.assertRaises(RetryableJobError):
                self.order.with_context(job_uuid="test-job-uuid")._omni_set_status(state.code, None)
        self.assertFalse(self.order.omni_state_error)

    def test_synchronous_connection_error_propagates_without_recording_business_error(self):
        """Synchronous action_omni_retry_status propagates ConnectionError and avoids recording business error."""
        state = self._create_state("SYNC_NET_ERR", confirm_order=True)
        self.order.write({
            "omni_status_code": state.code,
            "omni_state_error": False,
        })

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=requests.ConnectionError("Network outage during sync retry"),
        ):
            with self.assertRaises(requests.ConnectionError):
                self.order.action_omni_retry_status()

        self.assertFalse(self.order.omni_state_error)

    def test_channel_status_hook_returning_true_skips_configuration_steps(self):
        """Channel hook returning True bypasses configured steps without running them."""
        state = self._create_state("CUSTOM_CHANNEL_STATUS", confirm_order=True)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_handle_channel_status",
            return_value=True,
        ) as mock_channel_hook, patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=RuntimeError("Step should never execute when channel hook handles status"),
        ):
            res = self.order._omni_set_status(state.code, None)

        self.assertTrue(res)
        mock_channel_hook.assert_called_once_with(state.code)
        self.assertEqual(self.order.omni_status_applied_code, state.code)
        self.assertFalse(self.order.omni_state_error)
        self.assertEqual(self.order.state, "draft")

    def test_clearing_state_error_closes_alert_and_allows_fresh_alert(self):
        """Successful retry closes the order-status alert so a subsequent failure creates a new activity."""
        state = self._create_state("RETRY_ALERT_STATE", confirm_order=True)
        alert_key = f"order-status-{self.order.id}"
        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=UserError("First failure"),
        ):
            self.assertFalse(self.order._omni_set_status(state.code, None))
        first_act = self.env["mail.activity"].search([
            ("res_model", "=", "omni.store"),
            ("res_id", "=", self.store.id),
            ("omni_alert_key", "=", alert_key),
        ])
        self.assertEqual(len(first_act), 1)
        self.assertIn("First failure", first_act.note)

        # Retry succeeds -> clears omni_state_error and closes the activity.
        self.assertTrue(self.order.action_omni_retry_status())
        self.assertFalse(self.order.omni_state_error)
        self.assertFalse(self.env["mail.activity"].search([
            ("res_model", "=", "omni.store"),
            ("res_id", "=", self.store.id),
            ("omni_alert_key", "=", alert_key),
        ]))

        # A later failure on the same order creates a new activity with the new error note.
        state2 = self._create_state("RETRY_ALERT_STATE_2", validate_picking=True)
        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_validate_picking",
            side_effect=UserError("Second failure"),
        ):
            self.assertFalse(self.order._omni_set_status(state2.code, None))
        second_act = self.env["mail.activity"].search([
            ("res_model", "=", "omni.store"),
            ("res_id", "=", self.store.id),
            ("omni_alert_key", "=", alert_key),
        ])
        self.assertEqual(len(second_act), 1)
        self.assertIn("Second failure", second_act.note)

    def test_cancel_status_when_picking_done_does_not_cancel_and_alerts(self):
        """When any picking is in done state, a cancellation status does not cancel and alerts instead."""
        self.order.action_confirm()
        for picking in self.order.picking_ids:
            for move in picking.move_ids:
                move.quantity = move.product_uom_qty
            picking.button_validate()
        self.assertTrue(any(p.state == "done" for p in self.order.picking_ids))

        cancel_state = self._create_state("ORDER_CANCEL_EVENT", cancel_order=True)
        res = self.order._omni_set_status(cancel_state.code, None)

        self.assertTrue(res)
        self.assertNotEqual(self.order.state, "cancel")
        self.assertEqual(self.order.omni_status_applied_code, cancel_state.code)

        alert = self.store.activity_ids.filtered(lambda a: a.omni_alert_key == f"order-status-{self.order.id}")
        self.assertTrue(alert)
        self.assertIn("completed delivery", alert.summary)

    def test_company_isolated_omni_order_state(self):
        """An omni.order.state record cannot be accessed by users from another company."""
        state = self._create_state("COMPANY_A_STATUS", confirm_order=True)
        self.assert_company_isolated(state)

    def test_validate_picking_leaves_incoming_return_open(self):
        """Apply delivery validation while a customer return is awaiting receipt."""
        self.order.action_confirm()
        delivery = self.order.picking_ids
        self.assertEqual(delivery.picking_type_code, "outgoing")
        receipt = self.env["stock.picking"].create({
            "sale_id": self.order.id,
            "picking_type_id": self.order.warehouse_id.in_type_id.id,
            "location_id": delivery.location_dest_id.id,
            "location_dest_id": delivery.location_id.id,
            "move_ids": [Command.create({
                "product_id": self.product.id,
                "product_uom_qty": 1,
                "uom_id": self.product.uom_id.id,
                "sale_line_id": self.order.order_line.id,
                "location_id": delivery.location_dest_id.id,
                "location_dest_id": delivery.location_id.id,
            })],
        })
        receipt.action_confirm()
        self.assertIn(receipt, self.order.picking_ids)
        open_state = receipt.state
        self.assertNotIn(open_state, ("done", "cancel"))

        state = self._create_state("SHIPPED", validate_picking=True)
        self.assertTrue(self.order._omni_set_status(state.code), self.order.omni_state_error)
        self.assertEqual(delivery.state, "done")
        self.assertEqual(receipt.state, open_state)

    def test_order_line_rejects_nonpositive_quantity(self):
        """Reject explicit zero and negative quantities in the normalized contract."""
        for qty in (0, -1):
            with self.subTest(qty=qty), self.assertRaises(OmniError):
                self.store._omni_prepare_order_line_vals({"qty": qty}, {})

    def test_order_line_defaults_absent_quantity(self):
        """Missing and null quantities both represent one unit."""
        self.store.fallback_product_id = self.product
        for line in ({}, {"qty": None}):
            with self.subTest(line=line):
                vals = self.store._omni_prepare_order_line_vals(line, {})
                self.assertEqual(vals["product_uom_qty"], 1.0)

    def test_full_successful_status_workflow(self):
        """Full execution of confirm, picking validation, invoice creation, and invoice posting."""
        state = self._create_state(
            "COMPLETED_ORDER",
            confirm_order=True,
            validate_picking=True,
            create_invoice=True,
            validate_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )

        after_applied_calls = []

        def record_after_applied(code):
            after_applied_calls.append(code)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_after_status_applied",
            side_effect=record_after_applied,
        ):
            res = self.order._omni_set_status(state.code, None)

        self.assertTrue(res)
        self.assertEqual(self.order.state, "sale")
        self.assertTrue(self.order.picking_ids)
        self.assertTrue(all(p.state == "done" for p in self.order.picking_ids))
        self.assertTrue(self.order.invoice_ids)
        self.assertTrue(all(inv.state == "posted" for inv in self.order.invoice_ids))
        self.assertEqual(self.order.omni_status_applied_code, state.code)
        self.assertFalse(self.order.omni_state_error)
        self.assertEqual(after_applied_calls, [state.code])

    def test_builder_triggers_omni_set_status_for_non_cancelled_order(self):
        """Builder calls _omni_set_status for non-cancelled orders imported through input records."""
        self._create_state("READY_TO_SHIP", confirm_order=True)

        contract = {
            "id": "BUILDER_STATUS_TEST_01",
            "order_sn": "BUILDER_STATUS_TEST_01",
            "status": "READY_TO_SHIP",
            "buyer": {"name": "Status Buyer"},
            "order_lines": [{
                "product_code": "SKU-STATE-PROD",
                "item_name": "Status Item",
                "quantity": 1,
                "price": 50.0,
            }],
            "total": 50.0,
        }
        self.store.auto_create_products = True
        record = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "BUILDER_STATUS_TEST_01",
            "raw_data": contract,
            "update_required": False,
        })
        order = self.store._omni_create_order_from_input(record)

        self.assertEqual(order.omni_status_code, "READY_TO_SHIP")
        self.assertEqual(order.omni_status_applied_code, "READY_TO_SHIP")
        self.assertEqual(order.state, "sale")

    def test_omni_state_ids_company_check_blocks_mismatch(self):
        """Linking company B's state to company A's order raises for user allowed in both companies."""
        store_b = self.env["omni.store"].create({
            "name": "Store B",
            "channel": "none",
            "company_id": self.company_b.id,
        })
        state_b = self.env["omni.order.state"].create({
            "store_id": store_b.id,
            "code": "STATE_COMP_B",
            "name": "State Company B",
        })
        user_ab = self.env["res.users"].create({
            "name": "User Both Companies",
            "login": "user_ab",
            "email": "user_ab@example.com",
            "company_id": self.company.id,
            "company_ids": [Command.set([self.company.id, self.company_b.id])],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("sales_team.group_sale_manager").id,
                self.env.ref("omni_core.group_omni_manager").id,
            ])],
        })
        order_env = self.order.with_user(user_ab).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id]
        )
        with self.assertRaises(UserError) as cm:
            order_env.write({"omni_state_ids": [Command.link(state_b.id)]})
        self.assertIn("belongs to another company", str(cm.exception))

    def test_confirm_order_preserves_historical_date_order(self):
        """Automatic confirmation preserves historical date_order and propagates to order_date invoice."""
        historical_dt = fields.Datetime.to_datetime("2021-03-20 14:15:00")
        self.order.write({"date_order": historical_dt})

        state = self._create_state(
            "HISTORICAL_CONFIRM_INV",
            confirm_order=True,
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
            invoice_date_source="order_date",
        )
        res = self.order._omni_set_status(state.code, None)

        self.assertTrue(res)
        self.assertEqual(self.order.state, "sale")
        self.assertEqual(self.order.date_order, historical_dt)
        self.assertTrue(self.order.invoice_ids)
        expected_inv_date = fields.Date.context_today(self.order, historical_dt)
        self.assertEqual(self.order.invoice_ids[0].invoice_date, expected_inv_date)

    def test_invoice_step_with_existing_partial_invoice_invoices_remaining_balance(self):
        """Applying invoice step invoices remaining balance when a partial invoice exists."""
        self.order.action_confirm()
        inv_vals = self.order._prepare_invoice()
        inv_vals["invoice_line_ids"] = [Command.create({
            "name": self.product.name,
            "product_id": self.product.id,
            "quantity": 1.0,
            "price_unit": 50.0,
            "sale_line_ids": [Command.link(self.order.order_line[0].id)],
        })]
        partial_inv = self.env["account.move"].create(inv_vals)
        partial_inv.action_post()
        self.assertEqual(self.order.invoice_status, "to invoice")

        state = self._create_state(
            "BALANCE_INVOICE_STATE",
            create_invoice=True,
            validate_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )
        res = self.order._omni_set_status(state.code, None)
        self.assertTrue(res)
        self.assertEqual(len(self.order.invoice_ids), 2)
        self.assertEqual(self.order.invoice_status, "invoiced")
        self.assertTrue(all(inv.state == "posted" for inv in self.order.invoice_ids))

        # Idempotency check: applying again does not create another invoice
        res2 = self.order.action_omni_retry_status()
        self.assertTrue(res2)
        self.assertEqual(len(self.order.invoice_ids), 2)

    def test_invoice_step_failure_rolls_back_manual_qty_delivered(self):
        """Failed invoice creation inside step rolls back manual delivery quantity writes."""
        service_prod = self.env["product.product"].create({
            "name": "Manual Delivery Service",
            "type": "service",
            "invoice_policy": "delivery",
            "service_type": "manual",
            "company_id": self.company.id,
            "taxes_id": [Command.clear()],
        })
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "omni_store_id": self.store.id,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": service_prod.id,
                "product_uom_qty": 3.0,
                "price_unit": 40.0,
                "tax_ids": [Command.clear()],
            })],
        })
        order.action_confirm()
        self.assertEqual(order.order_line.qty_delivered_method, "manual")
        self.assertEqual(order.order_line.qty_delivered, 0.0)

        state = self._create_state(
            "FAIL_INVOICE_ROLLBACK",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )

        with patch.object(
            type(self.env["account.move"]),
            "create",
            side_effect=UserError("Simulated account.move creation error"),
        ):
            res = order._omni_set_status(state.code, None)

        self.assertFalse(res)
        self.assertIn("Simulated account.move creation error", order.omni_state_error)
        self.assertFalse(order.omni_status_applied_code)
        self.assertFalse(order.invoice_ids)
        self.assertEqual(order.order_line.qty_delivered, 0.0)

    def test_unconfirmed_order_invoice_step_fails_when_nothing_invoiceable(self):
        """A draft order with create_invoice step fails when nothing can be invoiced yet."""
        self.assertEqual(self.order.state, "draft")
        self.assertEqual(self.order.invoice_status, "no")

        state = self._create_state(
            "DRAFT_INVOICE_ONLY",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
        )
        res = self.order._omni_set_status(state.code, None)

        self.assertFalse(res)
        self.assertIn("Nothing can be invoiced yet for order", self.order.omni_state_error)
        self.assertFalse(self.order.omni_status_applied_code)
        self.assertFalse(self.order.invoice_ids)
        self.assertEqual(self.order.state, "draft")

    def _new_order(self, payment_type):
        """Create a confirmable synthetic order classified with the given omni_payment_type."""
        return self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "omni_store_id": self.store.id,
            "omni_payment_type": payment_type,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": self.product.id,
                "product_uom_qty": 2.0,
                "price_unit": 50.0,
                "tax_ids": [Command.clear()],
            })],
        })

    def _invoice_state(self, code, **kwargs):
        """Create a state that confirms and invoices, then posts the invoice."""
        kwargs.setdefault("invoice_journal_id", self.invoice_journal.id)
        return self._create_state(
            code,
            create_invoice=True,
            validate_invoice=True,
            **kwargs,
        )

    def test_prepaid_order_is_invoiced_at_ready_to_ship_dated_today_in_shop_tz(self):
        """Prepaid orders ignore invoice_cod_orders and get a posted invoice dated today in the shop time zone."""
        self.store.write({"shop_tz": "Asia/Ho_Chi_Minh"})
        state = self._invoice_state(
            "PREPAID_READY",
            confirm_order=True,
            invoice_cod_orders=False,
            invoice_date_source="invoice_creation_date",
        )
        order = self._new_order("online")

        self.assertTrue(order._omni_set_status(state.code, None))
        self.assertFalse(order.omni_state_error)
        self.assertEqual(len(order.invoice_ids), 1)
        self.assertEqual(order.invoice_ids.state, "posted")
        expected = fields.Date.context_today(order.with_context(tz="Asia/Ho_Chi_Minh"))
        self.assertEqual(order.invoice_ids.invoice_date, expected)

    def test_cod_order_waits_at_ready_to_ship_and_is_invoiced_at_completed(self):
        """COD orders skip a state with invoice_cod_orders off and are invoiced by a later enabled state."""
        ready = self._invoice_state(
            "COD_READY",
            confirm_order=True,
            invoice_cod_orders=False,
            invoice_date_source="order_date",
        )
        completed_journal = self.env["account.journal"].create({
            "name": "COD Completed Sales Journal",
            "code": "CCSJ",
            "type": "sale",
            "company_id": self.company.id,
        })
        completed = self._invoice_state(
            "COD_COMPLETED",
            confirm_order=True,
            invoice_cod_orders=True,
            invoice_journal_id=completed_journal.id,
            invoice_date_source="invoice_creation_date",
        )
        order = self._new_order("cod")
        order.date_order = fields.Datetime.now() - timedelta(days=5)

        self.assertTrue(order._omni_set_status(ready.code, None))
        self.assertFalse(order.omni_state_error)
        self.assertFalse(order.invoice_ids)

        self.assertTrue(order._omni_set_status(completed.code, None))
        self.assertFalse(order.omni_state_error)
        self.assertEqual(len(order.invoice_ids), 1)
        self.assertEqual(order.invoice_ids.state, "posted")
        self.assertEqual(order.invoice_ids.journal_id, completed_journal)
        expected = fields.Date.context_today(order.with_context(tz=order.omni_store_id.shop_tz or "UTC"))
        self.assertEqual(order.invoice_ids.invoice_date, expected)

    def test_cod_invoiced_at_to_confirm_receive_is_not_duplicated_by_completed(self):
        """A COD order invoiced at TO_CONFIRM_RECEIVE keeps one invoice when COMPLETED is replayed."""
        to_confirm = self._invoice_state("TO_CONFIRM_RECEIVE", confirm_order=True, invoice_cod_orders=True)
        completed = self._invoice_state("COD_DONE", confirm_order=True, invoice_cod_orders=True)

        first = self._new_order("cod")
        self.assertTrue(first._omni_set_status(to_confirm.code, None))
        self.assertEqual(len(first.invoice_ids), 1)
        self.assertEqual(first.invoice_ids.state, "posted")
        self.assertTrue(first._omni_set_status(completed.code, None))
        self.assertEqual(len(first.invoice_ids), 1)

        second = self._new_order("cod")
        self.assertTrue(second._omni_set_status(completed.code, None))
        self.assertEqual(len(second.invoice_ids), 1)
        self.assertEqual(second.invoice_ids.state, "posted")
        self.assertTrue(second.action_omni_retry_status())
        self.assertEqual(len(second.invoice_ids), 1)

    def test_unknown_and_unclassified_orders_wait_at_ready_to_ship_then_invoiced_at_completed(self):
        """Orders with unknown or unset omni_payment_type behave like COD for invoice_cod_orders."""
        ready = self._invoice_state("UNK_READY", confirm_order=True, invoice_cod_orders=False)
        completed = self._invoice_state("UNK_COMPLETED", confirm_order=True, invoice_cod_orders=True)
        for payment_type in ("unknown", False):
            with self.subTest(payment_type=payment_type):
                order = self._new_order(payment_type)

                self.assertTrue(order._omni_set_status(ready.code, None))
                self.assertFalse(order.omni_state_error)
                self.assertFalse(order.invoice_ids)

                self.assertTrue(order._omni_set_status(completed.code, None))
                self.assertFalse(order.omni_state_error)
                self.assertEqual(len(order.invoice_ids), 1)
                self.assertEqual(order.invoice_ids.state, "posted")

    def test_invoice_cod_orders_defaults_to_true_and_invoices_every_payment_type(self):
        """A state created without invoice_cod_orders keeps the previous behaviour for every payment type."""
        state = self._invoice_state("DEFAULT_INVOICE_COD", confirm_order=True)
        self.assertTrue(state.invoice_cod_orders)

        for payment_type in ("cod", "unknown", "online"):
            with self.subTest(payment_type=payment_type):
                order = self._new_order(payment_type)
                self.assertTrue(order._omni_set_status(state.code, None))
                self.assertFalse(order.omni_state_error)
                self.assertEqual(len(order.invoice_ids), 1)
                self.assertEqual(order.invoice_ids.state, "posted")

    def test_unexpected_step_error_redacts_db_and_logs_traceback(self):
        """Non-curated step errors store only the class name while logging the traceback server-side."""
        self.assertEqual(format_safe_error(ValueError("INTERNAL_DETAIL_XYZ")), "ValueError")
        self.assertEqual(format_safe_error(UserError("Readable user error")), "Readable user error")
        self.assertEqual(format_safe_error(ValidationError("Readable validation")), "Readable validation")

        state = self._create_state("FAIL_UNEXPECTED_STEP", confirm_order=True)
        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=ValueError("INTERNAL_DETAIL_XYZ"),
        ), self.assertLogs("odoo.addons.omni_core.models.sale_order_state", level="WARNING") as cm:
            res = self.order._omni_set_status(state.code, None)

        self.assertFalse(res)
        self.assertEqual(self.order.omni_state_error, "ValueError")
        self.assertNotIn("INTERNAL_DETAIL_XYZ", self.order.omni_state_error)
        alert = self.store.activity_ids.filtered(lambda a: a.omni_alert_key == f"order-status-{self.order.id}")
        self.assertTrue(alert)
        self.assertIn("ValueError", alert.note)
        self.assertNotIn("INTERNAL_DETAIL_XYZ", alert.note)
        log_output = "\n".join(cm.output)
        self.assertIn("INTERNAL_DETAIL_XYZ", log_output)
        self.assertIn("Traceback", log_output)

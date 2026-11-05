# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code
"""Tests for omnichannel status-driven order processing, workflow execution, and error handling."""
from unittest.mock import patch

import psycopg2.errors
import requests
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Command
from odoo.tests.common import tagged

from ..exceptions import RetryableJobError
from .common import OmniCase


@tagged("post_install", "-at_install")
class TestOmniOrderState(OmniCase):
    """Test suite for omni.order.state configuration and sale.order status workflow transitions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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
        """Network connection or timeout errors during step execution are converted to RetryableJobError."""
        state = self._create_state("NET_ERR_STATE", confirm_order=True)

        with patch.object(
            type(self.env["sale.order"]),
            "_omni_step_confirm_order",
            side_effect=requests.ConnectionError("Remote endpoint unreachable"),
        ):
            with self.assertRaises(RetryableJobError):
                self.order._omni_set_status(state.code, None)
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

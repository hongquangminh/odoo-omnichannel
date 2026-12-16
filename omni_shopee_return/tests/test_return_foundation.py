# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Hard gate: negative orders must restore the historical outgoing cost."""
import logging
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.tests.common import TransactionCase, tagged
from odoo.tools import mute_logger
from psycopg2 import IntegrityError, OperationalError

from .common import ReturnCase

_logger = logging.getLogger(__name__)


@tagged("post_install", "-at_install")
class TestReturnFoundation(ReturnCase):
    """Stop the slice if native Odoo valuation differs from the approved cost."""

    def _check_return_gate(self, origin):
        original_delivered = origin.order_line.qty_delivered
        self.assertIn("omni_is_return", self.env["sale.order"]._fields)
        order = self.make_return(origin, {origin.order_line: 1}, confirm=True)
        self.assertEqual(len(order.picking_ids), 1)
        picking = order.picking_ids
        self.assertEqual(picking.move_ids.origin_returned_move_id, origin.picking_ids.move_ids)
        self.assertTrue(picking.move_ids.to_refund)
        self.assertEqual(picking.picking_type_id, origin.picking_ids.picking_type_id.return_picking_type_id)
        self.assertEqual(picking.location_id, self.customer_location)
        self.assertEqual(picking.location_dest_id, self.warehouse.lot_stock_id)
        self.assertFalse(picking.location_id.valuation_account_id)
        self.assertFalse(picking.location_dest_id.valuation_account_id)
        before = self.product.total_value
        self.validate_picking(picking)
        self.assertEqual(order.order_line.qty_delivered, -1)
        self.assertEqual(origin.order_line.omni_qty_returned, 1)
        self.assertEqual(origin.order_line.qty_delivered, original_delivered)
        credit_note = order._create_invoices(final=True)
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.move_type, "out_refund")
        self.assertEqual(credit_note.amount_untaxed, 100000)
        self.assertEqual(credit_note.invoice_line_ids.sale_line_ids, order.order_line)
        credit_note.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        credit_note.action_post()
        move = picking.move_ids
        delta = self.product.total_value - before
        cogs = credit_note.line_ids.filtered(lambda line: line.display_type == "cogs")
        _logger.info(
            "RETURN_GATE %s: move_value=%s inventory_delta=%s origin_returned_move_id=%s "
            "picking=%s delivered=%s qty_returned=%s refund_type=%s untaxed=%s "
            "refund_lines=%s stock_entries=%s cogs=%s",
            self._testMethodName, move.value, delta, move.origin_returned_move_id.id,
            picking.picking_type_id.display_name, order.order_line.qty_delivered,
            origin.order_line.omni_qty_returned, credit_note.move_type, credit_note.amount_untaxed,
            credit_note.invoice_line_ids.sale_line_ids.ids, move.account_move_id.ids,
            [(line.account_id.code, line.account_id.name, line.debit, line.credit, line.balance) for line in cogs],
        )
        # Subtests preserve all independent valuation failures in the gate evidence.
        with self.subTest("return move value"):
            self.assertEqual(move.value, 60000)
        with self.subTest("inventory value increase"):
            self.assertEqual(delta, 60000)
        with self.subTest("no separate stock journal entry"):
            self.assertFalse(move.account_move_id)
        with self.subTest("credit note COGS"):
            self.assertEqual(len(cogs), 2)
            self.assertEqual(cogs.filtered(lambda line: line.account_id == self.stock_account).balance, 60000)
            self.assertEqual(cogs.filtered(lambda line: line.account_id == self.expense_account).balance, -60000)

    def test_negative_order_end_to_end(self):
        """Two sold at 100,000, one returned: stock and COGS restore 60,000."""
        self.receive(2, 60000)
        origin, _invoice = self.make_origin([(100000, 2)])
        self._check_return_gate(origin)

    def test_negative_order_cost_changed(self):
        """AVCO rises to 80,000; the returned sold unit must still restore 60,000."""
        self.receive(2, 60000)
        origin, _invoice = self.make_origin([(100000, 1)])
        self.assertEqual(origin.picking_ids.move_ids.value, -60000)
        self.receive(1, 100000)
        self.assertEqual(self.product.standard_price, 80000)
        self._check_return_gate(origin)

    def _delivered_origin(self, quantity=3, invoice=False):
        self.receive(quantity, 60000)
        return self.make_origin([(100000, quantity)], invoice=invoice)[0]

    def test_return_requires_origin(self):
        """An unlinked return cannot be saved."""
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.env["sale.order"].create({"partner_id": self.partner.id, "omni_is_return": True})

    def test_return_defaults_sequence_and_navigation(self):
        """Creating from an origin inherits its commercial context and uses RT numbers."""
        origin = self._delivered_origin()
        order = self.env["sale.order"].create({"omni_is_return": True, "omni_return_origin_id": origin.id})
        for name in ("partner_id", "company_id", "currency_id", "pricelist_id", "team_id"):
            self.assertEqual(order[name], origin[name])
        self.assertTrue(order.name.startswith("RT/"))
        self.assertEqual(origin.omni_return_order_ids, order)
        self.assertEqual(origin.omni_return_order_count, 1)
        self.assertEqual(order.action_view_omni_return_origin()["res_id"], origin.id)
        self.assertEqual(origin.action_view_omni_return_orders()["domain"], [("id", "in", order.ids)])

    def test_return_quantities_must_be_negative(self):
        """Product lines with zero or positive quantities are rejected; sections are allowed."""
        origin = self._delivered_origin()
        order = self.make_return(origin, {origin.order_line: 1})
        for quantity in (0, 1):
            with self.subTest(quantity=quantity), self.assertRaises(ValidationError), self.env.cr.savepoint():
                order.order_line.product_uom_qty = quantity
        self.env["sale.order.line"].create({
            "order_id": order.id, "display_type": "line_section", "name": "Returns",
        })

    def test_origin_cycles_rejected(self):
        """Neither self references nor a longer return-origin cycle can be saved."""
        origin = self._delivered_origin()
        order = self.make_return(origin, {origin.order_line: 1})
        for target in (order, origin):
            with self.subTest(target=target), self.assertRaises(ValidationError), self.env.cr.savepoint():
                target.omni_return_origin_id = order

    def test_confirmed_order_type_cannot_change(self):
        """Confirmed sales and returns cannot change their type."""
        origin = self._delivered_origin()
        order = self.make_return(origin, {origin.order_line: 1}, confirm=True)
        for record, value in ((origin, True), (order, False)):
            with self.subTest(record=record), self.assertRaises(ValidationError), self.env.cr.savepoint():
                record.omni_is_return = value

    def test_origin_line_product_and_uom_must_match(self):
        """Returns cannot use a different item or unit from the linked original line."""
        origin = self._delivered_origin()
        order = self.make_return(origin, {origin.order_line: 1})
        other = self.product.copy({"name": "Other return item"})
        unit = self.env["uom.uom"].create({"name": "Return Pair", "factor": 2})
        for values in ({"product_id": other.id}, {"product_uom_id": unit.id}):
            with self.subTest(values=values), self.assertRaises(ValidationError), self.env.cr.savepoint():
                order.order_line.write(values)

    def test_return_write_quantity_limit(self):
        """Draft creation and edits reject quantities beyond the delivered amount."""
        origin = self._delivered_origin(2)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.make_return(origin, {origin.order_line: 3})
        order = self.make_return(origin, {origin.order_line: 1})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            order.order_line.product_uom_qty = -3

    def test_partial_delivery_confirm_always_checks_limit(self):
        """An oversized draft stays draft on confirm even if the draft-check hook was skipped."""
        self.receive(2, 60000)
        origin, _invoice = self.make_origin([(100000, 2)], deliver=False, invoice=False)
        picking = origin.picking_ids
        picking.move_ids.write({"quantity": 1, "picked": True})
        picking.with_context(cancel_backorder=True)._action_done()
        self.assertEqual(origin.order_line.qty_delivered, 1)
        with patch.object(type(self.env["sale.order.line"]), "_omni_skip_return_quantity_check", return_value=True):
            order = self.make_return(origin, {origin.order_line: 2})
        with self.assertRaisesRegex(ValidationError, "1"), self.env.cr.savepoint():
            order.action_confirm()
        self.assertEqual(order.state, "draft")
        order.order_line.product_uom_qty = -1
        order.action_confirm()
        self.assertEqual(order.state, "sale")

    def test_return_limit_aggregates_lines(self):
        """Two individually valid lines must not bypass the aggregate return limit."""
        origin = self._delivered_origin(2)
        order = self.make_return(origin, {origin.order_line: 2})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            order.order_line.copy({
                "order_id": order.id, "product_uom_qty": -1, "omni_origin_line_id": origin.order_line.id,
            })

    def test_validate_return_quantity_locks_origin_and_rejects_over_return(self):
        """Origin sale lines are locked before summing confirmed returns, so over-return is rejected."""
        origin = self._delivered_origin(2)
        self.make_return(origin, {origin.order_line: 2}, confirm=True)
        execute, locked = self.env.cr.execute, []

        def wrapped(query, *args, **kwargs):
            params = args[0] if args else kwargs.get("params")
            text = query if isinstance(query, str) else str(query)
            if "FROM sale_order_line" in text and "FOR UPDATE" in text:
                locked.append(params)
            return execute(query, *args, **kwargs)

        with patch.object(self.env.cr, "execute", wrapped):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.make_return(origin, {origin.order_line: 1})
        self.assertTrue(locked)
        self.assertIn(origin.order_line.id, locked[0][0])

    def test_two_returns_reduce_remaining_quantity(self):
        """Only confirmed returns consume the remaining return allowance."""
        origin = self._delivered_origin(3)
        first = self.make_return(origin, {origin.order_line: 2})
        self.assertEqual(origin.order_line.omni_qty_returned, 0)
        first.action_confirm()
        self.assertEqual(origin.order_line.omni_qty_returnable, 1)
        second = self.make_return(origin, {origin.order_line: 1}, confirm=True)
        self.assertEqual(origin.order_line.omni_qty_returned, 3)
        self.assertEqual(origin.order_line.omni_qty_returnable, 0)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.make_return(origin, {origin.order_line: 1})
        second.action_cancel()
        self.assertEqual(origin.order_line.omni_qty_returnable, 1)

    def test_no_delivered_origin_move(self):
        """Without delivery the selector is empty and an allowed draft has no stock link."""
        origin, _invoice = self.make_origin([(100000, 1)], deliver=False, invoice=False)
        with patch.object(type(self.env["sale.order.line"]), "_omni_skip_return_quantity_check", return_value=True):
            order = self.make_return(origin, {origin.order_line: 1})
        move = self.env["stock.move"].new({
            "product_id": order.order_line.product_id.id,
            "uom_id": order.order_line.product_uom_id.id,
            "product_uom_qty": 1,
        })
        self.assertFalse(order.order_line._omni_origin_out_move_for_return(move))
        self.assertFalse(order.order_line.move_ids)

    def test_origin_move_two_deliveries(self):
        """Select the earliest move with enough remaining stock, accounting for pending returns."""
        self.receive(3, 60000)
        origin, _invoice = self.make_origin([(100000, 3)], deliver=False, invoice=False)
        first = origin.picking_ids
        first.move_ids.write({"quantity": 1, "picked": True})
        first.with_context(cancel_backorder=False)._action_done()
        second = first.backorder_ids
        self.validate_picking(second)
        self.assertEqual(origin.order_line.qty_delivered, 3)
        order = self.make_return(origin, {origin.order_line: 2}, confirm=True)
        self.assertEqual(order.picking_ids.move_ids.origin_returned_move_id, second.move_ids)
        next_order = self.make_return(origin, {origin.order_line: 1}, confirm=True)
        self.assertEqual(next_order.picking_ids.move_ids.origin_returned_move_id, first.move_ids)
        move = self.env["stock.move"].new({
            "product_id": next_order.order_line.product_id.id,
            "uom_id": next_order.order_line.product_uom_id.id,
            "product_uom_qty": 1,
        })
        self.assertFalse(next_order.order_line._omni_origin_out_move_for_return(move))

    def test_origin_move_split_delivery_plain(self):
        """A plain line delivered twice picks the earliest move that still covers the return."""
        self.receive(3, 60000)
        origin, _invoice = self.make_origin([(100000, 3)], deliver=False, invoice=False)
        first = origin.picking_ids
        first.move_ids.write({"quantity": 1, "picked": True})
        first.with_context(cancel_backorder=False)._action_done()
        self.validate_picking(first.backorder_ids)
        self.assertEqual(origin.order_line.qty_delivered, 3)
        order = self.make_return(origin, {origin.order_line: 1})
        line = order.order_line
        move = self.env["stock.move"].new({
            "product_id": line.product_id.id,
            "uom_id": line.product_uom_id.id,
            "product_uom_qty": 1,
        })
        self.assertEqual(line._omni_origin_out_move_for_return(move), first.move_ids)

    def test_origin_move_fallback_to_earliest_remaining(self):
        """A request spanning deliveries uses the earliest still available move."""
        self.receive(3, 60000)
        origin, _invoice = self.make_origin([(100000, 3)], deliver=False, invoice=False)
        first = origin.picking_ids
        first.move_ids.write({"quantity": 1, "picked": True})
        first._action_done()
        self.validate_picking(first.backorder_ids)
        order = self.make_return(origin, {origin.order_line: 3}, confirm=True)
        self.assertEqual(order.picking_ids.move_ids.origin_returned_move_id, first.move_ids)

    def test_invoice_selection_keeps_line_source(self):
        """A posted invoice on another line must not outrank the returned line's draft invoice."""
        self.receive(2, 60000)
        origin, _invoice = self.make_origin([(100000, 1), (200000, 1)], invoice=False)
        invoice_a = origin._create_invoices()
        invoice_a.invoice_line_ids.filtered(lambda line: origin.order_line[0] in line.sale_line_ids).unlink()
        invoice_a.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        invoice_a.action_post()
        invoice_b = origin._create_invoices()
        order = self.make_return(origin, {origin.order_line[0]: 1})
        self.assertEqual(order._omni_return_origin_invoice(), invoice_b)

    def test_invoice_selection_falls_back_to_order(self):
        """With no invoice on the returned line, prefer a posted invoice from the original order."""
        self.receive(2, 60000)
        origin, _invoice = self.make_origin([(100000, 1), (200000, 1)], invoice=False)
        invoice = origin._create_invoices()
        invoice.invoice_line_ids.filtered(lambda line: origin.order_line[0] in line.sale_line_ids).unlink()
        invoice.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        invoice.action_post()
        order = self.make_return(origin, {origin.order_line[0]: 1})
        self.assertEqual(order._omni_return_origin_invoice(), invoice)

    def test_credit_note_links_original_invoice_and_company_isolation(self):
        """A return credit note links its invoice and is unreadable by the other company's accountant."""
        origin = self._delivered_origin(1, invoice=True)
        order = self.make_return(origin, {origin.order_line: 1}, confirm=True)
        self.validate_picking(order.picking_ids)
        refund = order._create_invoices(final=True)
        self.assertEqual(refund.omni_return_origin_invoice_id, origin.invoice_ids)
        self.assertFalse(refund.reversed_entry_id)
        self.assert_company_isolated(refund, user=self.accountant_b)

    @mute_logger("odoo.sql_db")
    def test_return_reason_unique_and_shared(self):
        """Return reasons are global reference data with unique codes."""
        reason = self.env["omni.return.reason"].create({"name": "Damaged", "code": "SHOPEE_DAMAGED"})
        self.assertNotIn("company_id", reason._fields)
        self.assertEqual(reason.with_company(self.company_b).name, "Damaged")
        with self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.env["omni.return.reason"].create({"name": "Duplicate", "code": "SHOPEE_DAMAGED"})

    def test_origin_invoice_link_is_company_checked(self):
        """A credit note cannot reference an invoice from a different company."""
        origin = self._delivered_origin(1, invoice=True)
        journal = self.env["account.journal"].create({
            "name": "Other company journal", "code": "RTB", "type": "general", "company_id": self.company_b.id,
        })
        other = self.env["account.move"].create({"move_type": "entry", "journal_id": journal.id})
        with self.assertRaises(UserError), self.env.cr.savepoint():
            origin.invoice_ids.omni_return_origin_invoice_id = other

    def test_confirm_multiple_returns_aggregates_quantity(self):
        """Batch confirmation cannot confirm two drafts that jointly exceed delivered quantity."""
        origin = self._delivered_origin(3)
        first = self.make_return(origin, {origin.order_line: 2})
        second = self.make_return(origin, {origin.order_line: 2})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            (first | second).action_confirm()
        self.assertEqual((first | second).mapped("state"), ["draft", "draft"])

    def test_reason_sales_access_is_read_only(self):
        """Sales staff can select shared reasons but cannot alter their reference data."""
        self.user_a.write({"group_ids": [Command.link(self.env.ref("sales_team.group_sale_salesman").id)]})
        reason = self.env["omni.return.reason"].create({"name": "Damaged", "code": "DAMAGED"})
        self.assertEqual(reason.with_user(self.user_a).read(["name"])[0]["name"], "Damaged")
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            reason.with_user(self.user_a).name = "Changed"

    def test_sequence_uses_origin_company(self):
        """The origin company's sequence is used even from another active company."""
        self.env["ir.sequence"].search([
            ("code", "=", "omni.sale.return"), ("company_id", "=", self.company_b.id),
        ]).prefix = "RT/B/"
        origin = self.env["sale.order"].with_company(self.company_b).create({"partner_id": self.partner.id})
        order = self.env["sale.order"].create({"omni_is_return": True, "omni_return_origin_id": origin.id})
        self.assertEqual(order.company_id, self.company_b)
        self.assertTrue(order.name.startswith("RT/B/"))

    def test_missing_origin_move_warns_without_marketplace_data(self):
        """The move hook handles missing delivery with one fixed warning and no link."""
        origin, _invoice = self.make_origin([(100000, 1)], deliver=False, invoice=False)
        with patch.object(type(self.env["sale.order.line"]), "_omni_skip_return_quantity_check", return_value=True):
            order = self.make_return(origin, {origin.order_line: 1})
        # Isolate the stock hook; business confirmation normally forbids undelivered returns.
        with patch.object(type(self.env["sale.order.line"]), "_omni_validate_return_quantity_limit"):
            with self.assertLogs("odoo.addons.omni_shopee_return.models.sale_order_line_return", "WARNING") as logs:
                order.action_confirm()
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].getMessage(),
                         "Return stock move has no available delivered origin; using current cost.")
        self.assertFalse(order.picking_ids.move_ids.origin_returned_move_id)

    def test_company_return_sequence_exists_without_manual_setup(self):
        """A newly created company can create returns without a manually inserted sequence."""
        origin = self.env["sale.order"].with_company(self.company_b).create({"partner_id": self.partner.id})
        order = self.env["sale.order"].create({"omni_is_return": True, "omni_return_origin_id": origin.id})
        self.assertEqual(order.company_id, self.company_b)
        self.assertTrue(order.name.startswith("RT/"))
        sequences = self.env["ir.sequence"].search([
            ("code", "=", "omni.sale.return"), ("company_id", "=", self.company_b.id),
        ])
        self.assertEqual(len(sequences), 1)

    def test_return_line_cannot_use_another_orders_line(self):
        """Matching products cannot conceal a link to another sale order's delivered line."""
        origin = self._delivered_origin(2)
        other = self._delivered_origin(2)
        order = self.make_return(origin, {origin.order_line: 1})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            order.order_line.omni_origin_line_id = other.order_line
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            order.omni_return_origin_id = other

    def test_return_product_line_requires_origin_line(self):
        """Unlinked negative product lines cannot bypass the return quantity limit."""
        origin = self._delivered_origin(2)
        order = self.make_return(origin, {origin.order_line: 1})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            order.order_line.omni_origin_line_id = False
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.env["sale.order.line"].create({
                "order_id": order.id, "product_id": self.product.id,
                "product_uom_qty": -100, "price_unit": 100000,
            })

    def test_batch_credit_notes_keep_each_original_invoice(self):
        """Batch invoicing returns must retain an unambiguous original invoice for each credit note."""
        first = self._delivered_origin(1, invoice=True)
        second = self._delivered_origin(1, invoice=True)
        returns = self.env["sale.order"]
        for origin in (first, second):
            order = self.make_return(origin, {origin.order_line: 1}, confirm=True)
            self.validate_picking(order.picking_ids)
            returns |= order
        refunds = returns._create_invoices(final=True)
        self.assertEqual(len(refunds), 2)
        self.assertEqual(refunds.omni_return_origin_invoice_id, first.invoice_ids | second.invoice_ids)


@tagged("post_install", "-at_install")
class TestReturnQuantityConcurrency(TransactionCase):
    """Exercise confirmation on independent PostgreSQL transactions."""

    def _committed_return_pair(self):
        with self.registry.cursor() as cr:
            env = self.env(cr=cr, context={"tracking_disable": True})
            partner = env["res.partner"].create({"name": "Concurrent return customer"})
            product = env["product.product"].create({"name": "Concurrent return service", "type": "service"})
            origin = env["sale.order"].create({
                "partner_id": partner.id,
                "order_line": [Command.create({"product_id": product.id, "product_uom_qty": 1})],
            })
            origin.action_confirm()
            origin.order_line.qty_delivered = 1  # Services support manual delivery.
            drafts = env["sale.order"].create([{
                "omni_is_return": True, "omni_return_origin_id": origin.id,
                "order_line": [Command.create({
                    "product_id": product.id, "product_uom_qty": -1, "omni_origin_line_id": origin.order_line.id,
                })],
            } for _ in range(2)])
            draft_ids, origin_id = drafts.ids, origin.id
            template_id, partner_id = product.product_tmpl_id.id, partner.id

        def cleanup():
            with self.registry.cursor() as clean_cr:
                clean_env = self.env(cr=clean_cr, context={"tracking_disable": True})
                orders = clean_env["sale.order"]
                for records in (orders.browse(draft_ids), orders.browse(origin_id)):
                    records._action_cancel()
                    records.unlink()
                clean_env["product.template"].browse(template_id).unlink()
                clean_env["res.partner"].browse(partner_id).unlink()

        self.addCleanup(cleanup)
        return draft_ids

    @mute_logger("odoo.sql_db")
    def test_concurrent_confirmation_last_returnable_unit(self):
        """A stale confirmer must retry, then see that the winner consumed the unit."""
        first_id, second_id = self._committed_return_pair()
        with self.registry.cursor() as cr_a, self.registry.cursor() as cr_b:
            first = self.env(cr=cr_a)["sale.order"].browse(first_id)
            second = self.env(cr=cr_b)["sale.order"].browse(second_id)
            cr_b.execute("SHOW transaction_isolation")
            self.assertEqual(cr_b.fetchone()[0], "repeatable read")
            self.assertEqual((first.state, second.state), ("draft", "draft"))  # Pin both snapshots.
            first.action_confirm()
            # Bound the wait on A. Rolling back only the savepoint keeps B's old snapshot.
            cr_b.execute("SET LOCAL lock_timeout = '100ms'")
            with self.assertRaises(OperationalError) as lock_ctx, cr_b.savepoint():
                second.action_confirm()
            self.assertEqual(lock_ctx.exception.pgcode, "55P03")
            cr_a.commit()
            with self.assertRaises(OperationalError) as ser_ctx, cr_b.savepoint():
                second.action_confirm()
            self.assertEqual(ser_ctx.exception.pgcode, "40001")

        with self.registry.cursor() as retry_cr:
            orders = self.env(cr=retry_cr)["sale.order"]
            second = orders.browse(second_id)
            with self.assertRaisesRegex(ValidationError, "already returned: 1.*returnable: 0"), retry_cr.savepoint():
                second.action_confirm()
            self.assertEqual((orders.browse(first_id).state, second.state), ("sale", "draft"))
            self.assertEqual(second.omni_return_origin_id.order_line.omni_qty_returned, 1)

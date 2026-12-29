# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Gate: a phantom kit must keep its delivered cost through the return chain."""
from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import KitReturnCase


@tagged("post_install", "-at_install")
class TestKitReturnGate(KitReturnCase):
    """Stop the slice if the Odoo 20 kit return chain or its fixed costs differ."""

    def _on_hand(self, product):
        return self.env["stock.quant"]._get_available_quantity(product, self.warehouse.lot_stock_id)

    def _assert_credit_note(self, return_so, combo, expect_cogs):
        credit_note = return_so._create_invoices(final=True)
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.move_type, "out_refund")
        product_lines = credit_note.invoice_line_ids.filtered(lambda line: line.display_type == "product")
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines.product_id, combo)
        credit_note.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        credit_note.action_post()
        cogs = credit_note.line_ids.filtered(lambda line: line.display_type == "cogs")
        if expect_cogs:
            self.assertEqual(len(cogs), 2)
            self.assertEqual(
                cogs.filtered(lambda line: line.account_id == self.stock_account).balance, 90000,
            )
            self.assertEqual(
                cogs.filtered(lambda line: line.account_id == self.expense_account).balance, -90000,
            )
        else:
            self.assertFalse(cogs)
        return credit_note

    def _assert_receipt(self, return_so, expected_b=2, expected_c=4):
        picking = self.receive(return_so, {self.comp_b: 1, self.comp_c: 2})
        self.assertEqual(self._on_hand(self.comp_b), expected_b)
        self.assertEqual(self._on_hand(self.comp_c), expected_c)
        for move in picking.move_ids:
            self.assertEqual(move.origin_returned_move_id.product_id, move.product_id)
        value = {move.product_id: move.value for move in picking.move_ids}
        self.assertEqual(value[self.comp_b], 50000)
        self.assertEqual(value[self.comp_c], 40000)
        return picking

    def test_escrow_repair_keeps_phantom_kit_invoice_quantity(self):
        """Rebuild only the billing lines after the physical kit delivery."""
        self.receive_stock(self.comp_b, 1, 50000)
        self.receive_stock(self.comp_c, 2, 20000)
        order, _invoice = self.make_kit_origin(invoice=False)
        kit_line = order.order_line
        fee = self.env['product.product'].create({'name': 'Test escrow fee', 'type': 'service', 'taxes_id': []})
        carrier = self.env['delivery.carrier'].create({
            'name': 'Test carrier', 'product_id': fee.id, 'delivery_type': 'fixed',
        })
        order.write({
            'locked': False, 'omni_external_ref': 'TEST-ESCROW-KIT',
            'omni_tax_review_needed': True, 'omni_tax_review_reason': 'unknown',
            'order_line': [Command.create({
                'product_id': fee.id, 'price_unit': -30000, 'omni_tax_alloc_type': 'price_difference',
            })],
        })
        order.set_delivery_line(carrier, 20000)
        self.env['omni.input.record'].create({
            'name': order.omni_external_ref, 'store_id': self.shopee_store.id, 'order_id': order.id,
            'raw_data': {
                'order_sn': order.omni_external_ref, 'order_status': 'COMPLETED', 'total_amount': 100000,
                'currency': order.currency_id.name, 'buyer_payment_info': {'shipping_fee': 0},
                'order_income': {'buyer_paid_shipping_fee': 0, 'voucher_from_seller': 0},
            },
        })
        invoice = order._create_invoices()
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'applied': 1})
        self.assertEqual(order.invoice_ids, invoice)
        self.assertEqual((invoice.state, invoice.amount_total), ('draft', 100000))
        self.assertEqual(invoice.invoice_line_ids.filtered(lambda line: line.sale_line_ids == kit_line).quantity, 1)
        self.assertEqual(kit_line.qty_invoiced, 1)

    def test_kit_return_chain(self):
        """Sell, deliver, return and invoice one Combo A without changing delivered cost."""
        self.receive_stock(self.comp_b, 2, 50000)
        self.receive_stock(self.comp_c, 4, 20000)
        origin, _invoice = self.make_kit_origin()
        return_so = self.make_kit_return(origin, 1)
        self._assert_receipt(return_so)
        self._assert_credit_note(return_so, self.combo_a, expect_cogs=True)

    def test_company_b_kit_return_uses_company_b_recipe_and_stock(self):
        """A shop in company B returns only its own components and deliveries."""
        company = self.company_b
        sale_model = self.env["sale.order"].with_company(company)
        warehouse = sale_model.env["stock.warehouse"].search([("company_id", "=", company.id)], limit=1)
        self.assertTrue(warehouse)
        store = sale_model.env["omni.store"].create({
            "name": "Kit Shop B", "channel": "shopee", "state": "active",
            "company_id": company.id, "shopee_shop_id": "kit-company-b",
        })
        component, shared_kit = sale_model.env["product.product"].create([
            {"name": "Kit Component Company B", "company_id": company.id, "is_storable": True},
            {"name": "Shared Kit", "company_id": False, "is_storable": True},
        ])
        for bom_company, bom_component, ratio in (
            (self.company, self.comp_b, 1), (company, component, 3),
        ):
            self.env["mrp.bom"].with_company(bom_company).create({
                "product_tmpl_id": shared_kit.product_tmpl_id.id, "company_id": bom_company.id, "type": "phantom",
                "bom_line_ids": [Command.create({"product_id": bom_component.id, "product_qty": ratio})],
            })
        sale_model.env["stock.quant"]._update_available_quantity(component, warehouse.lot_stock_id, 3)
        origin = sale_model.create({
            "partner_id": self.partner.id, "warehouse_id": warehouse.id, "company_id": company.id,
            "omni_store_id": store.id,
            "order_line": [Command.create({"product_id": shared_kit.id, "product_uom_qty": 1})],
        })
        origin.action_confirm()
        self.validate_picking(origin.picking_ids)
        order = self.make_kit_return(origin, 1, confirm=False)
        order.omni_shopee_return_sn = "RET-KIT-COMPANY-B"
        order.action_confirm()
        receipt = self.receive(order, {component: 3})
        self.assertEqual(receipt.company_id, company)
        self.assertEqual(receipt.location_dest_id, warehouse.lot_stock_id)
        self.assertEqual(receipt.move_ids.product_id, component)
        self.assertEqual(receipt.move_ids.origin_returned_move_id, origin.picking_ids.move_ids)
        self.assertEqual(order.order_line._omni_kit_received(), {component.id: 3.0})

    def test_kit_return_chain_cost_changed(self):
        """A later purchase moves AVCO; the returned unit still restores the sold cost."""
        self.receive_stock(self.comp_b, 2, 50000)
        self.receive_stock(self.comp_c, 4, 20000)
        origin, _invoice = self.make_kit_origin()
        self.receive_stock(self.comp_b, 1, 80000)
        self.assertEqual(self.comp_b.standard_price, 65000)
        return_so = self.make_kit_return(origin, 1)
        self._assert_receipt(return_so, expected_b=3)
        self._assert_credit_note(return_so, self.combo_a, expect_cogs=True)

    def test_non_storable_kit_has_no_cogs(self):
        """Odoo 20 only values storable products, so a non-storable kit has no COGS lines."""
        combo = self._make_combo("Combo A non-storable", self.comp_b, self.comp_c, is_storable=False)
        self.receive_stock(self.comp_b, 2, 50000)
        self.receive_stock(self.comp_c, 4, 20000)
        origin, _invoice = self.make_kit_origin(product=combo)
        return_so = self.make_kit_return(origin, 1)
        self._assert_receipt(return_so)
        self._assert_credit_note(return_so, combo, expect_cogs=False)

    def test_origin_move_same_product_kit(self):
        """A partial kit return links each component move to its own product's delivery."""
        self.receive_stock(self.comp_b, 3, 50000)
        self.receive_stock(self.comp_c, 6, 20000)
        origin, _invoice = self.make_kit_origin(qty=3, deliver=False, invoice=False)
        first = origin.picking_ids
        for move in first.move_ids:
            quantity = 3 if move.product_id == self.comp_b else 2
            move.write({"quantity": quantity, "picked": True})
        first.with_context(cancel_backorder=False)._action_done()
        self.assertEqual(first.backorder_ids.move_ids.product_id, self.comp_c)
        self.validate_picking(first.backorder_ids)
        self.assertEqual(origin.order_line.qty_delivered, 3)
        first_moves = {move.product_id: move for move in first.move_ids}
        self.assertEqual(first_moves[self.comp_b].quantity, 3)
        self.assertEqual(first_moves[self.comp_c].quantity, 2)
        return_so = self.make_kit_return(origin, 1)
        picking = return_so.picking_ids
        self.assertEqual(len(picking), 1)
        self.assertEqual(len(picking.move_ids), 2)
        for move in picking.move_ids:
            self.assertEqual(move.origin_returned_move_id, first_moves[move.product_id])

    def test_origin_move_component_uom_differs(self):
        """A component in another UoM links to the delivered move that still has enough stock."""
        pack = self.env.ref("uom.product_uom_pack_6")
        packed = self._make_component("Kit Component Pack", 60000, uom=pack)
        combo = self._make_combo("Combo Pack", self.comp_b, packed)
        self.receive_stock(self.comp_b, 3, 50000)
        self.receive_stock(packed, 6, 60000)
        origin, _invoice = self.make_kit_origin(product=combo, qty=3, deliver=False, invoice=False)
        first = origin.picking_ids
        for move in first.move_ids:
            quantity = 3 if move.product_id == self.comp_b else 1
            move.write({"quantity": quantity, "picked": True})
        first.with_context(cancel_backorder=False)._action_done()
        self.validate_picking(first.backorder_ids)
        self.assertEqual(origin.order_line.qty_delivered, 3)
        first_moves = {move.product_id: move for move in first.move_ids}
        later_moves = {move.product_id: move for move in first.backorder_ids.move_ids}
        self.assertEqual(first_moves[packed].quantity, 1)
        self.assertEqual(later_moves[packed].quantity, 5)
        return_so = self.make_kit_return(origin, 1)
        picking = return_so.picking_ids
        self.assertEqual(len(picking), 1)
        self.assertEqual(len(picking.move_ids), 2)
        for move in picking.move_ids:
            self.assertEqual(move.uom_id, move.product_id.uom_id)
            expected = first_moves[self.comp_b] if move.product_id == self.comp_b else later_moves[packed]
            self.assertEqual(move.origin_returned_move_id, expected)

    def test_receive_helper_handles_zero_quantity_backorder(self):
        """Receiving zero of a component leaves a backorder that a second call completes."""
        self.receive_stock(self.comp_b, 2, 50000)
        self.receive_stock(self.comp_c, 4, 20000)
        origin, _invoice = self.make_kit_origin()
        return_so = self.make_kit_return(origin, 1)
        first = self.receive(return_so, {self.comp_b: 1})
        self.assertEqual(self._on_hand(self.comp_b), 2)
        self.assertEqual(self._on_hand(self.comp_c), 2)
        backorder = return_so.picking_ids.filtered(lambda item: item.state not in ("done", "cancel"))
        self.assertEqual(len(backorder), 1)
        self.assertEqual(backorder.move_ids.product_id, self.comp_c)
        self.assertEqual(backorder.move_ids.product_uom_qty, 2)
        second = self.receive(return_so, {self.comp_c: 2})
        self.assertNotEqual(first, second)
        self.assertEqual(set(return_so.picking_ids.mapped("state")), {"done"})
        self.assertEqual(self._on_hand(self.comp_b), 2)
        self.assertEqual(self._on_hand(self.comp_c), 4)

    def test_successive_returns_keep_distinct_delivery_avco(self):
        """Returns of the same kit restore the cost of each actual component delivery."""
        self.receive_stock(self.comp_b, 2, 50000)
        self.receive_stock(self.comp_c, 4, 20000)
        origin, _invoice = self.make_kit_origin(qty=2, deliver=False, invoice=False)
        first_delivery = origin.picking_ids
        for move in first_delivery.move_ids:
            move.write({"quantity": 1 if move.product_id == self.comp_b else 2, "picked": True})
        first_delivery.with_context(cancel_backorder=False)._action_done()
        self.receive_stock(self.comp_b, 1, 80000)
        self.receive_stock(self.comp_c, 2, 40000)
        second_delivery = first_delivery.backorder_ids
        self.validate_picking(second_delivery)
        self.assertEqual(origin.order_line.qty_delivered, 2)

        for delivery, expected in (
            (first_delivery, {self.comp_b: 50000, self.comp_c: 40000}),
            (second_delivery, {self.comp_b: 65000, self.comp_c: 60000}),
        ):
            order = self.make_kit_return(origin, 1)
            receipt = self.receive(order, {self.comp_b: 1, self.comp_c: 2})
            self.assertEqual(receipt.move_ids.origin_returned_move_id.picking_id, delivery)
            self.assertEqual({move.product_id: move.value for move in receipt.move_ids}, expected)

    def _make_fractional_kit(self, comp, name, bom_qty, lines):
        kg_uom = comp.uom_id
        kit = self.env["product.product"].create({"name": name, "is_storable": True})
        bom = self.env["mrp.bom"].create({
            "product_tmpl_id": kit.product_tmpl_id.id,
            "product_id": kit.id,
            "product_qty": bom_qty,
            "type": "phantom",
            "company_id": self.company.id,
            "bom_line_ids": [
                (0, 0, {"product_id": comp.id, "product_qty": qty, "uom_id": kg_uom.id})
                for qty in lines
            ],
        })
        return kit, bom

    def _return_during_bom_edit(self, temporary_qty, received=1.0):
        comp = self._make_component("Fractional component", 50000, self.env.ref("uom.product_uom_kgm"))
        self.receive_stock(comp, 10, 50000)
        kit, bom = self._make_fractional_kit(comp, "Fractional kit", 9, [1.0])
        kit.invoice_policy = "delivery"
        origin, _invoice = self.make_kit_origin(product=kit, qty=10)
        ret = self.make_kit_return(origin, 9, confirm=False)
        ret.write({
            "omni_shopee_return_sn": f"RET-EDIT-{origin.id}",
            "omni_shopee_return_solution": "RETURN_AND_REFUND",
        })
        ret.action_confirm()
        bom.bom_line_ids.product_qty = temporary_qty
        self.receive(ret, {comp: received})
        self.env.flush_all()
        bom.bom_line_ids.product_qty = 1.0
        return ret

    def test_restored_bom_standard_credit(self):
        """The native invoice button credits nine kits, less any quantity already credited."""
        for temporary_qty in (2.0, 0.8):
            with self.subTest(temporary_qty=temporary_qty):
                ret = self._return_during_bom_edit(temporary_qty)
                credit = ret._create_invoices(final=True)
                self.assertEqual(credit.move_type, "out_refund")
                self.assertEqual(credit.state, "draft")
                self.assertEqual(credit.invoice_line_ids.quantity, 9)
                self.assertEqual(ret.order_line.qty_delivered, -9)
                credit.invoice_line_ids.quantity = 4
                balance = ret._create_invoices(final=True)
                self.assertEqual(balance.move_type, "out_refund")
                self.assertEqual(balance.invoice_line_ids.quantity, 5)
                self.assertEqual(ret.order_line.qty_to_invoice, 0)

    def test_restored_bom_auto_credit(self):
        """Retry after restoring the recipe posts exactly one credit and clears the warning."""
        for temporary_qty in (2.0, 0.8):
            with self.subTest(temporary_qty=temporary_qty):
                ret = self._return_during_bom_edit(temporary_qty)
                ret._shopee_set_return_status("REFUND_PAID", abs(ret.amount_total))
                ret._shopee_credit_note_safely()
                ret._shopee_credit_note_safely()
                self.assertEqual(len(ret.invoice_ids), 1)
                self.assertEqual(ret.invoice_ids.state, "posted")
                self.assertEqual(ret.invoice_ids.move_type, "out_refund")
                self.assertEqual(ret.invoice_ids.invoice_line_ids.quantity, 9)
                self.assertNotIn(f"omni_kit_missing:{ret.id}", ret.activity_ids.mapped("omni_alert_key"))

    def test_restored_bom_short_receipt(self):
        """A real shortage still holds both paths and keeps a single warning."""
        ret = self._return_during_bom_edit(0.8, received=0.9)
        ret._shopee_set_return_status("REFUND_PAID", abs(ret.amount_total))
        ret._shopee_credit_note_safely()
        ret._shopee_credit_note_safely()
        with self.assertRaisesRegex(UserError, "Kit components not received yet"):
            ret._create_invoices(final=True)
        self.assertFalse(ret.invoice_ids)
        key = f"omni_kit_missing:{ret.id}"
        self.assertEqual(len(ret.activity_ids.filtered(lambda act: act.omni_alert_key == key)), 1)

    def test_fractional_kit_return_limit_after_increase(self):
        """Only a complete delivery of both rounded procurements permits returning all three kits."""
        comp = self._make_component("Measured component", 50000, self.env.ref("uom.product_uom_kgm"))
        self.receive_stock(comp, 2, 50000)
        kit, _bom = self._make_fractional_kit(comp, "Measured kit", 8, [1])
        for delivered, expected in ((0.37, 2), (0.38, 3)):
            with self.subTest(delivered=delivered):
                origin, _invoice = self.make_kit_origin(product=kit, deliver=False, invoice=False)
                line = origin.order_line
                self.assertAlmostEqual(line.move_ids.product_uom_qty, 0.13)
                line.product_uom_qty = 3
                self.assertAlmostEqual(line.move_ids.product_uom_qty, 0.38)
                self._deliver(origin, {comp: delivered})
                self.assertEqual(line._omni_kit_delivered_count(), expected)
                self.assertEqual(line._omni_returnable_basis(), expected)
                if expected == 3:
                    self.assertEqual(self.make_kit_return(origin, 3).state, "sale")
                else:
                    with self.assertRaisesRegex(ValidationError, r"returnable: 2\.0"):
                        self.make_kit_return(origin, 3)

    def test_fractional_kit_partial_return_not_held_when_bom_unchanged(self):
        """GitHub #248: fractional kit partial returns (including qty increases, 1/9, multi-line BoM) are not held."""
        kg_uom = self.env.ref("uom.product_uom_kgm")
        comp = self.env["product.product"].create({
            "name": "Return Fractional Kg Comp", "is_storable": True, "uom_id": kg_uom.id,
        })
        self.receive_stock(comp, 100.0, 50000)

        # 1) 1 kg / 8 kits: sell 3, return 1.
        kit_8, bom_8 = self._make_fractional_kit(comp, "Return Fractional 8", 8.0, [1.0])
        origin_8, _inv = self.make_kit_origin(product=kit_8, qty=3)
        ret = self.make_kit_return(origin_8, 1)
        self.assertEqual(ret.state, "sale")
        self.assertFalse(ret.order_line._omni_kit_return_hold_reason())

        # 2) 1 kg / 8 kits: sell 1, increase to 11, deliver all, return 10, receive all, create credit note.
        origin, _inv = self.make_kit_origin(product=kit_8, qty=1, deliver=False, invoice=False)
        origin.order_line.product_uom_qty = 11
        self.validate_picking(origin.picking_ids)
        origin._create_invoices().action_post()
        ret = self.make_kit_return(origin, 10, confirm=False)
        ret.write({"omni_shopee_return_sn": "RET-FRAC-INC", "omni_shopee_return_solution": "RETURN_AND_REFUND"})
        ret.action_confirm()
        self.assertEqual(ret.state, "sale")
        self.assertFalse(origin.order_line.omni_kit_recipe_mixed)
        self.validate_picking(ret.picking_ids)
        self.assertFalse(ret.order_line._omni_kit_shortages())
        self.assertEqual(ret._create_invoices(final=True).move_type, "out_refund")

        # 3) 1 kg / 9 kits (sell 10, return 9, receive all, create credit note) & 4) two BoM lines (sell 8, return 1).
        for idx, spec in enumerate((
            ("Return Fractional 9", 9.0, [1.0], 10, 9),
            ("Return Fractional Dup", 8.0, [1.0, 1.0], 8, 1),
        )):
            kit, _bom = self._make_fractional_kit(comp, spec[0], spec[1], spec[2])
            origin, _inv = self.make_kit_origin(product=kit, qty=spec[3])
            ret = self.make_kit_return(origin, spec[4], confirm=False)
            ret.write({"omni_shopee_return_sn": f"RET-FRAC-{idx}", "omni_shopee_return_solution": "RETURN_AND_REFUND"})
            ret.action_confirm()
            self.assertEqual(ret.state, "sale")
            self.validate_picking(ret.picking_ids)
            self.assertFalse(ret.order_line._omni_kit_shortages())
            self.assertEqual(ret._create_invoices(final=True).move_type, "out_refund")

        # 5) Small real BoM edit (1.0 -> 1.04 kg / 8 kits) must still hold the return.
        bom_8.bom_line_ids.product_qty = 1.04
        held = self.make_kit_return(origin_8, 2, confirm=False)
        self.assertIn("current kit recipe differs", held.order_line._omni_kit_return_hold_reason())

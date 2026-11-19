# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member
"""BoM change invalidation pushes updated or zero kit quantities."""

from odoo.fields import Command
from odoo.tests.common import tagged

from odoo.addons.omni_core.tests.common import FakeOmniAdapter  # pylint: disable=import-error,no-name-in-module

from .test_kit_inventory import KitInventoryCase


@tagged("post_install", "-at_install")
class TestBomChange(KitInventoryCase):
    """BoM mutation payloads for mapped phantom kits."""

    def _map_kit(self, kit, code):
        store = self._ensure_eligible(self.store)
        self.create_mapping(kit, store, code)
        loc = self.store_location(store)
        for line in kit.bom_ids.bom_line_ids:
            self.set_qty(line.product_id, 10, loc, log=False)
        self.log_change(kit, self.clock.now)
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertTrue(FakeOmniAdapter.shared_exported_inventory)
        return store, FakeOmniAdapter.shared_exported_inventory[0]

    def test_bom_change_payloads(self):
        """Each BoM mutation re-queues the kit with the right quantity, including zero."""
        comp_a = self._storable("Bom Change A")
        comp_b = self._storable("Bom Change B")
        kit = self._storable("Bom Change Kit")
        bom = self._phantom_bom(kit, [(comp_a, 1)])
        store, exports = self._map_kit(kit, "BOM-01")
        self.assertEqual(exports["BOM-01"][0]["qty"], 10.0)

        bom.write({"bom_line_ids": [Command.update(bom.bom_line_ids[:1].id, {"product_qty": 2})]})
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["BOM-01"][0]["qty"], 5.0)

        bom.write({
            "bom_line_ids": [Command.create({
                "product_id": comp_b.id,
                "product_qty": 1,
                "uom_id": comp_b.uom_id.id,
            })],
        })
        loc = self.store_location(store)
        self.set_qty(comp_b, 10, loc, log=False)
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["BOM-01"][0]["qty"], 5.0)

        bom.write({"active": False})
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["BOM-01"][0]["qty"], 0.0)

        bom.write({"active": True})
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["BOM-01"][0]["qty"], 5.0)

        bom.unlink()
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["BOM-01"][0]["qty"], 0.0)

    def _rerun(self):
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        return FakeOmniAdapter.shared_exported_inventory[0]

    def test_bom_product_change_requeues_old_and_new_kit(self):
        """Moving a BoM to another product re-queues both kits."""
        comp = self._storable("Retarget Comp")
        old_kit = self._storable("Retarget Old Kit")
        new_kit = self._storable("Retarget New Kit")
        bom = self._phantom_bom(old_kit, [(comp, 1)])
        store, _exports = self._map_kit(old_kit, "RET-OLD")
        self.create_mapping(new_kit, store, "RET-NEW")
        bom.write({"product_tmpl_id": new_kit.product_tmpl_id.id, "product_id": new_kit.id})
        exports = self._rerun()
        self.assertEqual(exports["RET-OLD"][0]["qty"], 0.0)
        self.assertEqual(exports["RET-NEW"][0]["qty"], 10.0)

    def test_direct_bom_line_write_and_unlink_requeue_kit(self):
        """Editing or deleting a BoM line directly re-queues the kit with the new quantity."""
        comp_a = self._storable("Line Comp A")
        comp_b = self._storable("Line Comp B")
        kit = self._storable("Line Kit")
        bom = self._phantom_bom(kit, [(comp_a, 1), (comp_b, 1)])
        self._map_kit(kit, "LINE-01")
        line_a = bom.bom_line_ids.filtered(lambda line: line.product_id == comp_a)
        line_a.product_qty = 2
        self.assertEqual(self._rerun()["LINE-01"][0]["qty"], 5.0)
        line_a.unlink()
        self.assertEqual(self._rerun()["LINE-01"][0]["qty"], 10.0)

    def test_archived_bom_falls_back_to_second_active_bom(self):
        """Archiving the first BoM exports the quantity of the next active BoM."""
        comp_a = self._storable("Fallback Comp A")
        comp_b = self._storable("Fallback Comp B")
        kit = self._storable("Fallback Kit")
        first = self._phantom_bom(kit, [(comp_a, 1)])
        second = self._phantom_bom(kit, [(comp_b, 2)])
        first.sequence, second.sequence = 1, 2
        _store, exports = self._map_kit(kit, "FALL-01")
        self.assertEqual(exports["FALL-01"][0]["qty"], 10.0)
        first.write({"active": False})
        self.assertEqual(self._rerun()["FALL-01"][0]["qty"], 5.0)

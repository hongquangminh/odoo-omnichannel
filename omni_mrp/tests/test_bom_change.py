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

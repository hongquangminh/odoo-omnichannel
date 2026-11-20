Omnichannel MRP — Odoo 20
=========================

Sells Shopee combos as **kits** (``phantom`` bills of materials) and keeps their
stock on the marketplace current. Depends on ``omni_core``, ``mrp`` and
``sale_mrp`` (Community). Tests never call the real API.

How to declare a combo
----------------------

1. Create the combo as a **goods** product and turn **Track Inventory
   (``is_storable``) ON. This is required.** Odoo 20 only values storable products
   (``_compute_valuation``): without it neither the sale nor the return of the combo
   has any cost of goods (the gate measured 0 instead of the expected reversal).
   Do not receive stock for the combo itself; a kit has no quant of its own, its
   stock is computed from its components.
2. Give it a BoM of type **Kit** (``phantom``) listing the components. Components
   must be storable.
3. Map the combo to the Shopee listing SKU. Components do not need a mapping.
4. Avoid editing the BoM of a combo that is on sale. A return of an order sold before
   the edit is held in draft (see ``omni_shopee_return_mrp``).

Stock pushed for kits
---------------------

* A kit is pushed with the quantity field configured on the store, read at the
  store location and company; Odoo computes kit availability itself.
* A change of any component also queues every parent kit (nested kits included, in
  every company that has an eligible store).
* Creating, editing, archiving or deleting a kit BoM or its lines, changing its
  product or its type queues the kit product before and after the change. A product
  that was mapped and stops being a kit (and is no longer storable) is pushed once
  with quantity 0.
* The sold recipe is stored on the sale order line when Odoo creates the component
  moves of the sale: ``omni_kit_recipe`` (kit unit and per-kit component quantities in their
  own units) and ``omni_kit_recipe_mixed`` when later procurements disagree. Returns
  use this snapshot, never the current BoM.

Deployment requirements
-----------------------

The dispatcher is configured in ``omni_core`` (see its README): ``max_cron_threads``
at least 2, and the dispatcher cron enabled. Exceptions to the 5-minute target
(forecast quantity, ``product_expiry``, refused listings, ledger write failures,
shared components) are listed there too.

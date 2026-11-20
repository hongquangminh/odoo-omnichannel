Shopee Returns for Kits — Odoo 20
=================================

Bridge module (``auto_install``) between ``omni_shopee_payment`` and ``omni_mrp``:
a returned combo comes back as the components that were really delivered, and no
credit note is posted while a component is missing. Community only.

Return flow
-----------

1. **Hold before procurement.** A Shopee return of a kit line is held *before* Odoo
   creates any receipt move when:

   * the original line has no recorded kit recipe, or the recipe is marked mixed;
   * the BoM Odoo would explode now differs from the recorded recipe;
   * a return receipt for that original line was already created outside
     Omnichannel (Warehouse "Return" button) and is not linked to a confirmed
     Omnichannel return.

   Automatic import leaves the return in **draft** with one activity
   ``omni_kit_hold:<return order id>`` stating the reason; a manual Confirm or a
   quantity increase raises a clear error and creates no move. Replaying the same
   Shopee return refreshes the reason of the open activity, and restoring a matching
   BoM lets the order be confirmed.
2. **Receipt.** Odoo's own return machinery creates the receipt from the BoM, which
   step 1 has just checked equals the recorded recipe. The returnable quantity of a
   kit line is the floored number of kits delivered, computed from the recorded
   recipe.
3. **Complete-receipt gate.** The credit-note blocker (automatic and manual button,
   both invoicing policies) refuses while any component of the recorded recipe,
   times the returned kits, is not fully received on *this return line*, with
   units converted to the recorded component unit. It also refuses when the recipe
   evidence is missing or mixed. Plain lines keep the slice-2 rule.
4. **Missing-component activity.** While components are missing, one activity
   ``omni_kit_missing:<return order id>`` lists each missing component and
   quantity. It is created or updated whenever a return receipt is validated (by
   any warehouse user) and by the credit-note backlog cron (90 days), and marked
   done when everything is back; the credit note then follows. Recipient: the
   store's alert user, then the salesperson of the original order. Drafts never
   get this activity.

A fully received kit counts as delivered for Odoo's invoicing quantity even when the
live BoM changed after the return was confirmed.

Operator notes
--------------

* There is no "skip the block" button. Receive the missing components, or create the
  credit note manually in Accounting.
* A return created from Odoo's own Return button is never matched automatically with
  a Shopee return request: it needs manual reconciliation.
* Combos must be storable (see the ``omni_mrp`` README).

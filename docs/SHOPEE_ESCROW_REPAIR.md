# Repair historical Shopee escrow with a draft invoice

1. Sync Shopee returns and drain the return queue before selecting orders. Check each order in Seller Center: `REQUESTED`, `JUDGING`, and `SELLER_DISPUTE` may not yet be visible to Odoo. Do not select orders with cancellations or returns.
2. Ask accounting to confirm that the draft has not been issued as an e-invoice outside Odoo. An unnumbered, unsent draft in Odoo is not proof of this. Exclude any draft whose external issuance status is unknown. Capture every line on both the order and invoice, with quantities, taxes, voucher, shipping, and totals.
3. From an authorized Odoo shell, preview an explicit batch of order IDs with `orders._shopee_repair_escrow()` (default limit 20, maximum 100). Compare both the order and invoice before/after values to escrow. Run `env.cr.rollback()` after preview and on any error.
4. Apply only the verified batch with `orders._shopee_repair_escrow(apply=True)`. Check the results, the original invoice ID and draft status, and the line snapshots. Immediately `env.cr.commit()` if the result is accepted, or `env.cr.rollback()` if not; do not leave locks open.
5. The invoice stays on VAT review, with its activity unchanged. A `COMPLETED` webhook or status retry can otherwise run the invoice validation step. Accounting must review the new lines, select the appropriate resolution, and explicitly use **Approve and Post**. This repair neither posts nor sends invoices and does not create payments.

## Recover a missing or pending Shopee escrow

Escrows cannot be deleted from Odoo. When an escrow needs no automatic settlement, use **Mark as Handled Manually** so the record and its reason remain in chatter.

If an escrow was deleted before deletion was blocked, or was fetched from the order without a release time and its release is older than the 24-hour discovery overlap:

1. Check the order's actual escrow release date in Shopee Seller Center.
2. Open **Omnichannel > Finance > Recover Escrow** (requires both Omnichannel User and Accounting User permissions for the store's company).
3. Select the Shopee store, enter the exact `Order SN`, and enter a release date range in the shop's timezone (up to 31 days) covering the Seller Center release date.
4. Click **Recover Escrow**. Odoo reuses a known release time or queries Shopee's escrow release list (`get_escrow_list`) for that window, queues the standard `_shopee_sync_escrow` job with Shopee's real `escrow_release_time`, and logs who requested the recovery and when in the store chatter.
5. Once the queued job runs, the escrow follows the normal settlement flow. Re-running recovery on an already settled or manually handled escrow creates no duplicate escrow, payment, or journal entry. Clicking twice at the same moment may queue two jobs, but never creates a duplicate escrow, payment, or journal entry.

When the store has an order cut-off, recovery checks it before queuing. Nothing is queued in these two cases, and the store chatter records the result:

- `excluded`: the order was created before the cut-off. Settle its escrow in the legacy system.
- `unverified`: Shopee gave no verifiable creation date. Try again later; if this persists, check the order number in Seller Center and contact technical support.

From an authorized Odoo shell (as a user with Omnichannel and Accounting permissions for the store's company), the same operation is available as:

```python
store.action_shopee_recover_escrow('ORDER_SN', '2026-09-01', '2026-09-07')
```

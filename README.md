# odoo-omnichannel

An e-commerce marketplace integration core for Odoo 20 (Community base, also runs on Enterprise), built for Vietnamese businesses, with Shopee as the first marketplace. The code is written from scratch, with no dependency on or copying from the `integration` module (VentorTech); the background-job infrastructure uses only OCA `queue_job`. Every business guarantee is tied to a proving test (see [`docs/GUARANTEES.md`](docs/GUARANTEES.md)).

## Version & platform

- **Target version: Odoo 20 only.** The modules cannot be installed on Odoo 19 (differences in `ir.access`, `escape_like_value`, `get_str`/`set_str`, `mail_tracking`...). There is no 19.0 branch.
- **Community base, Enterprise optional.** `depends` contains only Community modules and OCA `queue_job`; CI runs the Community image. On Enterprise the modules behave the same and no EE module is required.
- **Standard Enterprise connectors** (`sale_shopee`, `sale_tiktok`, `sale_lazada`): for Shopee, use `omni_*` for every slice, because the standard version has no returns, escrow reconciliation, credit notes, wallet, fee invoices, per-location stock or webhooks (#5). For TikTok/Lazada, trial the standard connector on staging before deciding whether to write `omni_tiktok`/`omni_lazada`.

## Module list

- `omni_core`: The shared framework (stores, webhook framework, raw-data storage, order building, mapping, customers, state-driven processing, jobs through OCA `queue_job`). *(Slice 0–1, done)*
- `omni_shopee`: Shopee connection, order import, shipping, inventory, products. *(Slice 1)*
- `omni_shopee_return`: Shopee returns and refunds. *(Slice 2)*
- `omni_shopee_payment`: Shopee escrow reconciliation and credit notes. *(Slice 2)*
- `omni_mrp`: Combos as kits (`phantom` BoM), putting kits into the inventory push, snapshotting the kit recipe on the sale line. *(MRP slice)*
- `omni_shopee_return_mrp`: `auto_install` bridge: return a combo with exactly the components that were delivered, and block the credit note when components are received short. *(MRP slice)*
- `omni_shopee_wallet`: Synchronize and reconcile the Shopee wallet. *(Slice 3B)*
- `omni_shopee_invoice`: Settle the monthly service-fee invoice. *(Slice 3)*
- `omni_shopee_report`: Profit and loss report per Shopee store. *(FIN-01)*

## Environment & test commands

The Docker Compose dev stack lives at `~/Workspaces/odoo/20.0`:

```bash
docker compose up -d
```

Command to test all 9 modules on a fresh database (CI installs the same 9 modules, plus a separate job that installs `omni_core` alone; `queue_job` comes from OCA/queue, see `.github/workflows/ci.yml`):

```bash
docker compose exec -T db dropdb -U odoo --if-exists --force omni_test
docker compose exec -T odoo odoo -c /etc/odoo/odoo.conf -d omni_test \
  -i omni_core,omni_shopee,omni_shopee_payment,omni_shopee_return,omni_mrp,omni_shopee_return_mrp,omni_shopee_invoice,omni_shopee_wallet,omni_shopee_report \
  --test-enable --test-tags /omni_core,/omni_shopee,/omni_shopee_payment,/omni_shopee_return,/omni_mrp,/omni_shopee_return_mrp,/omni_shopee_invoice,/omni_shopee_wallet,/omni_shopee_report \
  --without-demo=True --stop-after-init \
  --workers=0 --http-port=8079
```

To try only `omni_core`: use `-i omni_core --test-tags /omni_core` to also verify core's dependencies when no connector is installed. `--without-demo=all` is the old syntax; since Odoo 19 the value must be a boolean.

*Note:* In Odoo 20 (`odoo/tests/suite.py`), the per-module test statistics (`odoo.tests.stats`) count the `setUpClass` and `tearDownClass` entries of every test class too. So a test class with 2 test methods records 4 tests in the statistics.

## Webhook deployment requirements

Webhooks run with `auth="public"` and no database parameter in the path. So at deployment, each database must have its own domain, or a `dbfilter` configured to select exactly one database for each domain that receives webhooks.

Both Shopee routes (store level and app level) cap the body at 1 MiB; anything larger returns `413` before the HMAC is computed. For requests admitted by the rate limiter, both return the same `401` with the body `{"error": "Unauthorized"}` for an unknown store/shop, a missing/wrong Authorization, a wrong HMAC or a mismatched shop. JSON is parsed only after a valid HMAC, and event pushes must match the authenticated store’s `shop_id`. A signed Verify request without `shop_id` (integer code 0 and nonblank `data.verify_info`) is acknowledged without dispatch. The app-level route must check every Shopee store before reading the shop from the JSON and reuses the HMAC for stores that share a key/URL, so its cost still grows with the number of stores; details and the limits of reducing timing differences: [B6 / issue #13](docs/WEBHOOK_REVIEW_B6.md).

Reverse proxy (nginx `limit_req`, `client_max_body_size 1m`), `proxy_mode` and a separate push key for each environment: [webhook operations guide / issue #27](docs/DEPLOY_WEBHOOK_OPS.md).

The current rate limits and how to configure them for both Shopee routes are described in the [webhook deployment guide](docs/DEPLOY_WEBHOOK_OPS.md#rate-limits-in-odoo-66-142).

## Shopee wallet reconciliation (slice 3B)

The `omni_shopee_wallet` module synchronizes each store's Shopee wallet, keeps the wallet transaction ledger continuous, and books each transaction into the slice 2 documents (escrow payment, credit note, wallet entry, withdrawal); a transaction that does not match goes to review or is booked to the suspense account. Configuration guide, cron, queue, the Odoo 20 cron auto-disable threshold and how to handle a chain break: [`omni_shopee_wallet/README.rst`](omni_shopee_wallet/README.rst); the guarantees and the tests that prove them: [`docs/GUARANTEES.md`](docs/GUARANTEES.md).

- **Permissions:** accountants do **not** need Omnichannel access. The wallet settings live in the *Shopee Wallet Settings* section of the store (group `omni_core.group_omni_manager`); accountants work only on wallet transactions, balance checks and sync status, displayed by `store_name`, without reading the store record.
- **Menus:** the two entries **Wallet Transactions** and **Wallet Balance Checks** are under **Omnichannel → Finance**, and **Wallet Sync** is under **Omnichannel → Technical** (administrators, debug mode), for `account.group_account_user` and `account.group_account_manager` (in Odoo 20 the accounting manager only pulls in `group_account_invoice`, so both groups are set on each menu and on the parent menu). Only the **accounting manager** can: close a credit note that has a difference, cancel a booking, reopen, accept a chain break, reset the opening balance; an accountant can retry, book to the suspense account and mark as handled manually.
- **Alerts written on records the accountant can read:** alert activities (a chain break from the third occurrence, sync stopped, a malformed page, a late withdrawal) sit on the wallet transaction or the sync state, never on `omni.store`, so the recipient can open the link without needing to read the store.
- **Cron:** set the `user_id` of `omni_shopee_wallet.ir_cron_shopee_wallet` to the same ordinary user already used for the escrow and returns crons; `uid=1` makes the cron stop before any work. `max_cron_threads` must be at least 2.

## Permissions

The system separates privileges between two user groups:

- **`Omnichannel / User`** (`omni_core.group_omni_user`): View store information and trigger order-import actions. When the user clicks a button ("Import Orders Now", import a skipped order again with "Import This Order", "Retry" a failed record), the background job is queued and executed under that same user's access. So to import orders from a button, the user needs additionally Sales access (`sales_team.group_sale_salesman`), partner-creation access (`base.group_partner_manager`), plus Inventory and Accounting (Invoicing) access appropriate to the order state-processing steps (verified by the test `test_omni_user_import_end_to_end`).
- **Periodic order-import process**: Each new store's scheduled import cron initially runs as `omni_core.user_omni_sync` (`omni-sync@noreply.local`), which is provisioned in XML (`noupdate="1"`) with `base.main_company` only. **Multi-company setup (mandatory before enabling import on a shop in another company):** an administrator must explicitly add that company to `omni_core.user_omni_sync`'s allowed companies (`company_ids`), or assign a dedicated company-authorized user on the store's cron. Store creation intentionally does not auto-grant companies to `user_omni_sync` (enforced by `test_sync_user_cannot_import_orders_for_an_unassigned_company`); without the company grant, the cron raises `AccessError` every 5 minutes and Odoo 20 deactivates it after 5 failures over 7 days.
- **Imported data and state configuration**: Users have read-only access to `omni.order.state`; only the Administrator can create/edit/delete workflows. Users keep create/read/update access on `omni.input.record` and `omni.external.mapping` so that a job running as the user who clicked can store raw data, processing state and mappings; they cannot delete these two record types. The Administrator keeps full create/read/update/delete access.
- **Escrow and returns crons (mandatory before enabling sync)**: Create a dedicated user other than OdooBot/uid=1, with `omni_core.group_omni_user`, `sales_team.group_sale_salesman_all_leads` (which includes `sales_team.group_sale_salesman`, avoiding an `AccessError` from the *Personal Order Lines* rule when the origin order belongs to another salesman) and `account.group_account_user`; the allowed companies must contain every company that has a store, and ownership/sales-team access must allow processing all related orders. Assign this user as the `user_id` of `omni_shopee_payment.ir_cron_shopee_escrow`, `omni_shopee_return.ir_cron_shopee_sync_returns` and `omni_shopee_return.ir_cron_shopee_sync_returns_daily`. Both entry points stop before any processing/enqueueing and log one ERROR per run if `env.su=True` (this includes uid=1 and an ordinary user that has been elevated). An XML `noupdate="1"` does not fix `user_id` on upgrade. Do not create the user or grant access through XML.
- **Escrow accounting**: Has its own menu under Accounting, with no Omnichannel access needed. The **Fetch Escrow** button on the sale order needs both Omnichannel and Accounting, plus read access to the store. A salesman cannot read `raw_data`; escrow links only to orders of the same company. The order state only creates/posts invoices and has no payment-writing flag; automatic payments go through escrow.
- **Fee-invoice accounting**: Four menu entries (list and import) under Omnichannel and under Accounting, for the accounting group; accountants do not need Omnichannel access to import a fee invoice or settle it. The store is chosen through a narrow helper (reads only the `omni.store` of allowed companies and returns the id and name), so accountants cannot read the store record; list, filter, group and search by `store_name`.
- **`Omnichannel / Administrator`** (`omni_core.group_omni_manager`): For administrators who configure stores and manage the catalog/warehouse: Shopee OAuth connection, importing Shopee products, exporting inventory and managing/synchronizing stock locations (`omni.store.location`).

## Sync warning

Installing alongside `sale_shopee` causes no model/field errors because core's extension fields all use the `omni_` prefix. However, **never let `sale_shopee` and `omni_shopee` sync the same shop at the same time**, to avoid data conflicts and duplicated orders.

`omni_shopee` blocks activating a store if the optional model `shopee.shop` has a record with the same `shop_identifier` and `active=True`, regardless of company or the Shopee status (`status`). Archive the shop in `sale_shopee` before activating `omni_shopee`. The block also applies when creating an active store, writing the state directly, changing the shop code, or switching the channel of an active store; no `sale_shopee` dependency is added.

**Limitation:** The block checks only when the `omni_shopee` side configuration changes. Re-enabling/creating a shop from the `sale_shopee` side afterwards, a conflicting configuration that already existed before the upgrade, or two simultaneous activations on the two connectors are not prevented. Inheriting a standard model to block the reverse direction through Odoo mechanisms would need a bridge module depending on both connectors; this module does not use dynamic registry patching. The administrator must keep exactly one connector active per shop, including across several Odoo databases.

## Warning-marker upgrade (#28)

When upgrading `omni_shopee`, `omni_shopee_return` and `omni_shopee_payment` to
`20.0.1.0.1`, update all three modules before running the workers/crons again. The upgrade script
converts the old To-Do activities into separate types for imports holding the watermark, imports needing technical attention and
escrow accounting errors. The refund-difference warning keeps its old message type and is tagged
with `mail.message.omni_shopee_refund_key` by currency ID and amount; the translated text is
for display only. These markers do not depend on the active language or the current translation.

The script recognizes the released English/Vietnamese titles, even when `vi_VN` has been disabled;
it does not change recipients or content, nor delete existing duplicate warnings. For the chatter, it tags only
notifications on orders of Shopee stores (a return is counted by its origin order's store) whose title and amount/currency
match a recognizable old warning. Warnings edited by hand, custom translations made before the upgrade or orders
whose currency has changed need separate review. This is a one-time data migration; at runtime
message titles or content are no longer compared to decide whether to create a new warning.

## Event-driven inventory push and combos (MRP slice)

Technical details: [`omni_core`](omni_core/README.rst), [`omni_mrp`](omni_mrp/README.rst), [`omni_shopee_return_mrp`](omni_shopee_return_mrp/README.rst). Operational summary:

- **Declaring a combo:** a goods product, **with `is_storable` mandatory** (without it, both selling and returning the combo have no cost), a Kit BoM (`phantom`), components also `is_storable`; map the combo to a Shopee SKU; do not receive stock for the combo itself; avoid editing the BoM of a combo that is on sale (the return of an order sold before the edit is held in draft).
- **A single sending path:** the global cron `ir_cron_omni_inventory_dispatch` runs every minute. Each store's hourly cron, the **Export Inventory** button and re-enabling the inventory push **only queue work** (they record a full-sync request) and do not send by themselves; a large store may need several runs.
- **The 5-minute deadline:** a stock change must reach Shopee within 5 minutes, or the store's alert recipient gets a "late inventory push" activity (`omni_inventory_late:<store>`). This activity **does not complete itself**: the recipient reads it and marks it done. `max_cron_threads` must be **at least 2**, because the 5-minute deadline needs a free cron thread.
- **Exceptions to the 5-minute deadline:** forecast stock (`virtual_available`), expiry dates (`product_expiry`), a listing rejected by Shopee (one `omni_inventory_refused:<store>` activity, no retry), ledger-write errors (only the hourly cron makes up for them), and a "sellable" total that can exceed real stock when combos share components.
- **Superuser exception:** the inventory-push cron runs as `base.user_root` on purpose (the owner's decision, spec 6.3). Unlike the slice 2 escrow and returns crons in the Permissions section (those two stop when `env.su=True`): the pusher only reads the ledger, queue, mappings and stock; calls the API; writes the queue and alert activities; and writes no orders or accounting documents.
- **Combo returns:** a Shopee return with a kit line is held in draft (activity `omni_kit_hold:<return>`) before the receipt is created if the stored recipe is missing, the recipe is mixed, the current BoM differs from the recipe that was sold, or an out-of-flow return picking already exists. The credit note is blocked (both automatic and manual, under both invoicing policies) until every component of the return line has been fully received; while components are missing there is an `omni_kit_missing:<return>` activity listing what is short, which completes itself once everything is received.

## Business & Technical guarantees

The list of business guarantees (Spec 5.3) and the tests that prove each guarantee are in [`docs/GUARANTEES.md`](docs/GUARANTEES.md).

## Shopee reconciliation (slice 2)

Escrow is at **Omnichannel → Finance → Settle Escrow** with a shortcut at **Accounting → Shopee Marketplace**. Both menus are for the accounting group; a return awaiting its origin order is at **Omnichannel → Exceptions**. Accountants do not need Omnichannel access to retry escrow or mark it as handled manually; only the accounting manager can cancel a settlement and reopen a record that was handled manually.

The **Fetch Escrow** button on the sale order requires Omnichannel access, accounting access and store read access at the same time. The button only refreshes figures; it does not grant a release watermark to an escrow that has not been released. The order-state configuration only creates/posts invoices; do not add a payment-writing flag when using `omni_shopee_payment`. Automatic payments are created only through the escrow reconciliation flow.

Before an upgrade, stop the related crons/workers and review every old pending Shopee `queue.job` whose stored recordset has `su=True`, at minimum `_shopee_sync_escrow`, `_shopee_post_from_backlog`, `_shopee_credit_note_safely`, `_shopee_process_return` and every job derived from them. Do not limit it by commit or filter only on the `shopee_escrow:*` identity. Keep the evidence, cancel/clean up per the procedure, then let an ordinary user with enough access re-queue them or reconcile by hand; do not replay an `su=True` job directly. Changing `ir.cron.user_id` does not change the access stored in the job. See step 5 of the upgrade checklist in the [payment README](omni_shopee_payment/README.rst). `shop_tz` must be correct. Stage C only makes up for returns created in the last 90 days; past that the accountant creates the credit note by hand. A warehouse user without Invoicing receives goods normally, and Stage C handles the accounting later. A discovery of more than 10,000 orders per hour may hit `EscrowListingIncomplete`; the watermark only advances past slices that were fully scanned.

Queue configuration:

```ini
[queue_job]
channels = root:4,root.shopee:2
```

Detailed checklists and notes on the part ported from XEDAP `7c945c2`: [returns](omni_shopee_return/README.rst), [escrow and credit notes](omni_shopee_payment/README.rst). The slice 2 content in the Permissions/Reconciliation sections above is new guidance following the spec and implementation decisions; content ported into the READMEs is identified at each section in the two module READMEs.

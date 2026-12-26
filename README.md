# odoo-omnichannel

An e-commerce marketplace integration core for Odoo 20 (Community base, also runs on Enterprise), built for Vietnamese businesses, with Shopee as the first marketplace. The code is written from scratch, with no dependency on or copying from the `integration` module (VentorTech); the background-job infrastructure uses only OCA `queue_job`. Every business guarantee is tied to a proving test (see [`docs/GUARANTEES.md`](docs/GUARANTEES.md)).

## Version & platform

- **Target version: Odoo 20 only.** The modules cannot be installed on Odoo 19 (differences in `ir.access`, `escape_like_value`, `get_str`/`set_str`, `mail_tracking`...). There is no 19.0 branch.
- **Community base, Enterprise optional.** `depends` contains only Community modules and OCA `queue_job`; CI runs the Community image. On Enterprise the modules behave the same and no EE module is required.
- **Standard Enterprise connectors** (`sale_shopee`, `sale_tiktok`, `sale_lazada`): for Shopee, use `omni_*` for every slice, because the standard version has no returns, escrow reconciliation, credit notes, wallet, fee invoices, per-location stock or webhooks (#5). For TikTok/Lazada, trial the standard connector on staging before deciding whether to write `omni_tiktok`/`omni_lazada`.

## Module list

- `omni_core`: The shared framework (stores, webhook framework, raw-data storage, order building, mapping, customers, state-driven processing, jobs through OCA `queue_job`). *(Slice 0–1, done — [`README.rst`](omni_core/README.rst))*
- `omni_shopee`: Shopee connection, order import, shipping, inventory, products. *(Slice 1 — [`README.rst`](omni_shopee/README.rst))*
- `omni_shopee_return`: Shopee returns and refunds. *(Slice 2 — [`README.rst`](omni_shopee_return/README.rst))*
- `omni_shopee_payment`: Shopee escrow reconciliation and credit notes. *(Slice 2 — [`README.rst`](omni_shopee_payment/README.rst))*
- `omni_mrp`: Combos as kits (`phantom` BoM), putting kits into the inventory push, snapshotting the kit recipe on the sale line. *(MRP slice — [`README.rst`](omni_mrp/README.rst))*
- `omni_shopee_return_mrp`: `auto_install` bridge: return a combo with exactly the components that were delivered, and block the credit note when components are received short. *(MRP slice — [`README.rst`](omni_shopee_return_mrp/README.rst))*
- `omni_shopee_wallet`: Synchronize and reconcile the Shopee wallet. *(Slice 3B — [`README.rst`](omni_shopee_wallet/README.rst))*
- `omni_shopee_invoice`: Settle the monthly service-fee invoice. *(Slice 3 — [`README.rst`](omni_shopee_invoice/README.rst))*
- `omni_shopee_report`: Profit and loss report per Shopee store. *(FIN-01 — [`README.rst`](omni_shopee_report/README.rst))*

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

## Roles and cron lookup

Detailed operational checklists live in each module's README. Key groups and cron accounts:

| Area | Cron / entry point | Required user & groups | Details |
| --- | --- | --- | --- |
| Order import (UI buttons) | *Import Orders Now*, *Import This Order*, *Retry* | `omni_core.group_omni_user` + `sales_team.group_sale_salesman` + `base.group_partner_manager` (+ Inventory/Invoicing per workflow steps) | [`omni_core/README.rst`](omni_core/README.rst), [`omni_shopee/README.rst`](omni_shopee/README.rst) |
| Order import (scheduled) | Per-store import cron | Defaults to `omni_core.user_omni_sync` (`base.main_company` only; grant extra companies explicitly before multi-company import) | [`omni_shopee/README.rst`](omni_shopee/README.rst) |
| Store admin / OAuth / catalog | Store config, OAuth, products, stock locations | `omni_core.group_omni_manager` | [`omni_shopee/README.rst`](omni_shopee/README.rst) |
| Inventory push | `ir_cron_omni_inventory_dispatch` (every minute) | `base.user_root` *(intentional superuser exception; reads stock/mappings, calls API, writes queue & alerts only; `max_cron_threads >= 2`)* | [`omni_core/README.rst`](omni_core/README.rst), [`omni_mrp/README.rst`](omni_mrp/README.rst) |
| Escrow & returns sync | `omni_shopee_payment.ir_cron_shopee_escrow`, `omni_shopee_return.ir_cron_shopee_sync_returns`, `omni_shopee_return.ir_cron_shopee_sync_returns_daily` | Dedicated non-root user (`env.su=False`): `omni_core.group_omni_user` + `sales_team.group_sale_salesman_all_leads` + `account.group_account_user`, allowed on every store's company | [`omni_shopee_return/README.rst`](omni_shopee_return/README.rst), [`omni_shopee_payment/README.rst`](omni_shopee_payment/README.rst) |
| Escrow / credit notes (UI) | **Omnichannel → Finance → Settle Escrow** / **Accounting → Shopee Marketplace** | `account.group_account_user` (retry, manual) or `account.group_account_manager` (cancel, reopen); **Fetch Escrow** also requires Omnichannel + store read | [`omni_shopee_payment/README.rst`](omni_shopee_payment/README.rst) |
| Wallet sync & ledger | `omni_shopee_wallet.ir_cron_shopee_wallet` | Same ordinary non-root user as escrow/returns (`max_cron_threads >= 2`); accountants need only `account.group_account_user` / `account.group_account_manager` (no Omnichannel access) | [`omni_shopee_wallet/README.rst`](omni_shopee_wallet/README.rst) |
| Monthly fee invoices | Four menus under Omnichannel and Accounting | `account.group_account_user` / `account.group_account_manager` (no Omnichannel access required) | [`omni_shopee_invoice/README.rst`](omni_shopee_invoice/README.rst) |
| P&L report vs Dashboard | `omni.shopee.pnl.report` | Ex-VAT in `shop_tz` (vs Dashboard gross VAT-inclusive in `env.tz`); see reconciliation example | [`omni_shopee_report/README.rst`](omni_shopee_report/README.rst) |

Queue configuration:

```ini
[queue_job]
channels = root:4,root.shopee:2
```

Imported data notes: `omni_core.group_omni_user` has read-only access to `omni.order.state` and create/read/update (no delete) on `omni.input.record` and `omni.external.mapping`. `omni_core.group_omni_manager` has full CRUD.

## Sync warning

Never let Enterprise `sale_shopee` and `omni_shopee` sync the same shop at the same time. Exact blocking rules and limitations: [`omni_shopee/README.rst`](omni_shopee/README.rst).

## Warning-marker upgrade (#28)

When upgrading `omni_shopee`, `omni_shopee_return` and `omni_shopee_payment` to `20.0.1.0.1`, update all three modules before restarting workers/crons. The one-time migration converts legacy To-Do activities into distinct types and tags chatter refund-difference warnings with `mail.message.omni_shopee_refund_key` by currency ID and amount (recognizing released English/Vietnamese titles). Manually edited warnings or custom pre-upgrade translations need separate review.

## Event-driven inventory push and combos (MRP slice)

Technical details: [`omni_core`](omni_core/README.rst), [`omni_mrp`](omni_mrp/README.rst), [`omni_shopee_return_mrp`](omni_shopee_return_mrp/README.rst).

- Declare combos as `is_storable` goods with a Kit BoM (`phantom`) and `is_storable` components; map to a Shopee SKU and avoid editing active BoMs.
- All inventory triggers queue work for `ir_cron_omni_inventory_dispatch` (5-minute SLA; `max_cron_threads >= 2`). Exceptions: `virtual_available`, `product_expiry`, listing rejections (`omni_inventory_refused:<store>`), ledger-write errors, and shared-component combos.
- Combo returns hold in draft (`omni_kit_hold:<return>`) if the snapshot recipe is missing, mixed, drifted, or has an out-of-flow return picking; credit notes stay blocked until every component is received (`omni_kit_missing:<return>`).

## Business & Technical guarantees

The list of business guarantees (Spec 5.3) and the tests that prove each guarantee are in [`docs/GUARANTEES.md`](docs/GUARANTEES.md).

## Slice 2–3B operational references

- Returns, Stage C 90-day catch-up window and XEDAP `7c945c2` port notes: [`omni_shopee_return/README.rst`](omni_shopee_return/README.rst).
- Escrow reconciliation, `su=True` pending `queue.job` pre-upgrade review (step 5) and `EscrowListingIncomplete`: [`omni_shopee_payment/README.rst`](omni_shopee_payment/README.rst).
- Shopee wallet ledger, chain breaks and alert activities: [`omni_shopee_wallet/README.rst`](omni_shopee_wallet/README.rst).
- Monthly fee invoice import and settlement: [`omni_shopee_invoice/README.rst`](omni_shopee_invoice/README.rst).
- Shopee P&L report and Dashboard reconciliation example: [`omni_shopee_report/README.rst`](omni_shopee_report/README.rst).

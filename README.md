# odoo-omnichannel

An e-commerce marketplace integration core for Odoo 20 (Community base, also runs on Enterprise), built for Vietnamese businesses, with Shopee as the first marketplace. The code is written from scratch, with no dependency on or copying from the `integration` module (VentorTech); the background-job infrastructure uses only OCA `queue_job`. Every business guarantee is tied to a proving test (see [`docs/GUARANTEES.md`](docs/GUARANTEES.md)).

## Version & platform

- **Target version: Odoo 20 only.** The modules cannot be installed on Odoo 19 (differences in `ir.access`, `escape_like_value`, `get_str`/`set_str`, `mail_tracking`...). There is no 19.0 branch.
- **Community base, Enterprise optional.** `depends` contains only Community modules and OCA `queue_job`; CI runs the Community image. On Enterprise the modules behave the same and no EE module is required.
- **Standard Enterprise connectors** (`sale_shopee`, `sale_tiktok`, `sale_lazada`): for Shopee, use `omni_*` for every slice, because the standard version has no returns, escrow reconciliation, credit notes, wallet, fee invoices, per-location stock or webhooks (#5). For TikTok/Lazada, trial the standard connector on staging before deciding whether to write `omni_tiktok`/`omni_lazada`.

## Module list

- [`omni_core`](omni_core/README.rst): Shared framework (stores, webhook framework, raw-data storage, order building, mapping, customers, state-driven processing, inventory dispatch, jobs via OCA `queue_job`). *(Slice 0–1, done)*
- [`omni_shopee`](omni_shopee/README.rst): Shopee connection, OAuth, order import, webhooks, shipping, inventory, products, `sale_shopee` coexistence guard. *(Slice 1)*
- [`omni_shopee_return`](omni_shopee_return/README.rst): Shopee returns and refunds. *(Slice 2)*
- [`omni_shopee_payment`](omni_shopee_payment/README.rst): Shopee escrow reconciliation and credit notes. *(Slice 2)*
- [`omni_mrp`](omni_mrp/README.rst): Combos as kits (`phantom` BoM), kit inventory push, sale-line kit recipe snapshot. *(MRP slice)*
- [`omni_shopee_return_mrp`](omni_shopee_return_mrp/README.rst): `auto_install` bridge for kit returns and short-receipt credit-note blocking. *(MRP slice)*
- [`omni_shopee_wallet`](omni_shopee_wallet/README.rst): Synchronize and reconcile the Shopee wallet. *(Slice 3B)*
- [`omni_shopee_invoice`](omni_shopee_invoice/README.rst): Settle the monthly service-fee invoice. *(Slice 3)*
- [`omni_shopee_report`](omni_shopee_report/README.rst): Profit and loss report per Shopee store, period and order. *(FIN-01)*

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

## Quick reference: Permissions & Crons

Queue configuration used by Shopee modules (`odoo.conf`):

```ini
[queue_job]
channels = root:4,root.shopee:2
```

Set `max_cron_threads` to **at least 2** so the 1-minute inventory dispatcher and wallet cron are not starved by longer crons.

### Permissions

| Role / Group | Scope | Omnichannel access needed? | Details |
| :--- | :--- | :---: | :--- |
| `omni_core.group_omni_user` | View stores, trigger order import / retry jobs (needs Sales, `base.group_partner_manager`, Inventory/Invoicing as required by order states), read `omni.order.state`, create & retry `omni.input.record`, create `omni.external.mapping`. Imported order data, skipping an order, and what an existing mapping points to can only be changed by an Omnichannel Administrator; such a mapping change, or an import that moves a code to another record, is noted on the store. | Yes | [`omni_core`](omni_core/README.rst), [`omni_shopee`](omni_shopee/README.rst) |
| `omni_core.group_omni_manager` | Configure stores, OAuth/paste-token, products, inventory export, stock locations, wallet/payment/invoice settings, import holds & tax maps. | Yes | [`omni_shopee`](omni_shopee/README.rst) |
| `omni_core.user_omni_sync` (`noupdate="1"`) | Default user of per-store order-import cron. Provisioned with `base.main_company` only — **explicitly add allowed companies** before enabling import in another company. | Yes (sync user) | — |
| `account.group_account_user` | Escrow, fee invoices, wallet transactions/balance checks, retry, book to suspense, mark handled manually. Cannot edit escrow figures, states or fee lines directly (managers neither). Cannot read `omni.store` or `raw_data` (except **Fetch Escrow** button on sale orders, which requires both Omnichannel + Accounting + store read). | No | [`payment`](omni_shopee_payment/README.rst), [`wallet`](omni_shopee_wallet/README.rst), [`invoice`](omni_shopee_invoice/README.rst) |
| `account.group_account_manager` | All accounting manager actions (cancel settlement, reopen, close credit note with difference, accept chain break, reset opening balance); implies `omni_shopee_report.group_omni_report_user` (in Odoo 20 does **not** imply `group_account_user`). | No | [`payment`](omni_shopee_payment/README.rst), [`wallet`](omni_shopee_wallet/README.rst), [`invoice`](omni_shopee_invoice/README.rst) |
| `omni_shopee_report.group_omni_report_user` | Read-only access to `omni.shopee.pnl.report` within allowed companies. | No | [`omni_shopee_report`](omni_shopee_report/README.rst) |
| Dedicated escrow/returns/wallet cron user | Regular user (not `uid=1`) with `omni_core.group_omni_user`, `sales_team.group_sale_salesman_all_leads` (includes `group_sale_salesman`), `account.group_account_user`, and every store's company in `company_ids`. | Yes | [`payment`](omni_shopee_payment/README.rst), [`return`](omni_shopee_return/README.rst), [`wallet`](omni_shopee_wallet/README.rst) |
| `base.group_system` | Read-only access to `omni.shopee.webhook.inbox`. | — | [`omni_shopee`](omni_shopee/README.rst) |

### Crons

| Cron XML ID | Schedule | Required `user_id` | Superuser (`env.su`) | Module README |
| :--- | :--- | :--- | :--- | :--- |
| `omni_core.ir_cron_omni_inventory_dispatch` | Every 1 min | `base.user_root` | Allowed (by design; no orders/accounting written) | [`omni_core`](omni_core/README.rst) |
| `omni_shopee.ir_cron_shopee_shop_auth_check` | Daily | Default | Standard | [`omni_shopee`](omni_shopee/README.rst) |
| `omni_shopee.ir_cron_shopee_webhook_inbox` | Every 1 min | `base.user_root` | Allowed (by design) | [`omni_shopee`](omni_shopee/README.rst) |
| `omni_shopee.ir_cron_shopee_webhook_inbox_cleanup` | Daily | `base.user_root` | Allowed (by design) | [`omni_shopee`](omni_shopee/README.rst) |
| `omni_shopee.ir_cron_shopee_webhook_inbox_monitor` | Every 1 min | `base.user_root` | Allowed (by design) | [`omni_shopee`](omni_shopee/README.rst) |
| `omni_shopee_return.ir_cron_shopee_sync_returns` | Hourly (3h) | Dedicated regular user | **Stops & logs ERROR** | [`omni_shopee_return`](omni_shopee_return/README.rst) |
| `omni_shopee_return.ir_cron_shopee_sync_returns_daily` | Daily (7d) | Dedicated regular user | **Stops & logs ERROR** | [`omni_shopee_return`](omni_shopee_return/README.rst) |
| `omni_shopee_payment.ir_cron_shopee_escrow` | Hourly | Dedicated regular user | **Stops & logs ERROR** | [`omni_shopee_payment`](omni_shopee_payment/README.rst) |
| `omni_shopee_wallet.ir_cron_shopee_wallet` | Hourly | Dedicated regular user | **Stops & logs ERROR** | [`omni_shopee_wallet`](omni_shopee_wallet/README.rst) |

`omni_shopee_invoice` and `omni_shopee_report` have **no cron**. XML `noupdate="1"` never updates `ir.cron.user_id` on upgrade; verify it directly on the target database.

## Detailed guides by module

- **Webhooks & deployment:** routes, `1 MiB` body cap, HMAC verification, nginx, `proxy_mode`, separate push keys, and rate limits — [`omni_shopee/README.rst`](omni_shopee/README.rst), [`docs/WEBHOOK_REVIEW_B6.md`](docs/WEBHOOK_REVIEW_B6.md), [`docs/DEPLOY_WEBHOOK_OPS.md`](docs/DEPLOY_WEBHOOK_OPS.md).
- **`sale_shopee` coexistence & `#28` upgrade:** activation guard and `20.0.1.0.1` warning-marker migration — [`omni_shopee/README.rst`](omni_shopee/README.rst).
- **Inventory dispatch & combo kits (MRP):** 5-minute SLA, `is_storable` requirement, recipe snapshots, and kit-return gates — [`omni_core/README.rst`](omni_core/README.rst), [`omni_mrp/README.rst`](omni_mrp/README.rst), [`omni_shopee_return_mrp/README.rst`](omni_shopee_return_mrp/README.rst).
- **Returns, escrow & credit notes (slice 2):** setup checklist, old `su=True` `queue.job` review before upgrade, 90-day Stage C window, `shop_tz`, and `EscrowListingIncomplete` — [`omni_shopee_return/README.rst`](omni_shopee_return/README.rst), [`omni_shopee_payment/README.rst`](omni_shopee_payment/README.rst).
- **Wallet reconciliation (slice 3B):** VND journal checks, opening gap, chain breaks, Odoo 20 cron auto-disable recovery, and empty-page verification — [`omni_shopee_wallet/README.rst`](omni_shopee_wallet/README.rst).
- **Monthly fee invoices (slice 3):** XML/itemised import, bill accounting date, decision table, manual entry, and synthetic benchmark — [`omni_shopee_invoice/README.rst`](omni_shopee_invoice/README.rst).
- **Profit & loss report (FIN-01):** anti-double-counting rules, `WALLET_ROW_OFFSET`, and menus — [`omni_shopee_report/README.rst`](omni_shopee_report/README.rst).
- **Business & technical guarantees:** [`docs/GUARANTEES.md`](docs/GUARANTEES.md).

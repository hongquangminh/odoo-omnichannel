# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Working conventions (the ladder, the merge gate, the GATE-01 real-data scan, source language/i18n, Conventional Commits, the review checklist) are in [AGENTS.md](AGENTS.md). Read and follow them before changing code. README.md holds the operations guide (permissions, crons, webhooks, queue); `docs/GUARANTEES.md` lists the business guarantees together with the tests that prove them.

@AGENTS.md

## Common commands

The repo is an Odoo 20 addons directory inside the Docker Compose stack at `~/Workspaces/odoo/20.0` (it mounts `extra-addons` as `/mnt/extra-addons`). Run every Odoo/lint command from that directory, **inside the `odoo` container** (the host has no flake8, and pylint on the host reports import-errors because it cannot import `odoo`).

```bash
cd ~/Workspaces/odoo/20.0 && docker compose up -d

# Tests: always on a fresh DB. Run one class / one method with /module:Class.method
docker compose exec -T db dropdb -U odoo --if-exists --force omni_test
docker compose exec -T odoo odoo -c /etc/odoo/odoo.conf -d omni_test \
  -i omni_core --test-enable --test-tags /omni_core:TestOmniCoreInstall.test_queue_job_available \
  --without-demo=True --stop-after-init --workers=0 --http-port=8079
# Full 9-module suite: see README.md section "Environment & test commands" (or OMNI_ALL_MODULES in ci.yml)

# Lint (inside the container)
docker compose exec -T -w /mnt/extra-addons/odoo-omnichannel odoo sh -c \
  'flake8 . && pylint --rcfile=.pylintrc omni_core omni_shopee omni_shopee_return omni_shopee_payment omni_mrp omni_shopee_return_mrp omni_shopee_invoice omni_shopee_wallet omni_shopee_report'
```

The "garden" checks and CI tools are plain Python scripts that run on the host from the repo root (each script has an accompanying `test_*.py`; CI runs both):

```bash
python3 .github/scripts/check_orm_loop_search.py --baseline .garden/baseline.json
python3 .github/scripts/check_sudo_explained.py --baseline .garden/baseline.json
python3 .github/scripts/check_odoo20_gettext.py     # forbids `from odoo import _`
python3 .github/scripts/check_sql_fstring.py        # forbids f-strings in cr.execute
python3 .github/scripts/check_guarantee_refs.py     # every file.py::Class::method in GUARANTEES.md must exist
python3 .github/scripts/check_i18n.py
```

The pre-commit hooks (`.pre-commit-config.yaml`) re-run exactly these ratchets, so an unexplained `.sudo()`, a search inside a loop, or an f-string `cr.execute` is blocked when it exceeds the `.garden/baseline.json` baseline. Lowering the baseline is fine; do not raise the baseline to get around a check. Rules and evidence: `.garden/rules.md`.

## Architecture

Odoo 20 Community + OCA `queue_job`; 9 `omni_*` modules, one "slice" per group. Dependency graph:

```
omni_core ─┬─ omni_shopee ── omni_shopee_return ── omni_shopee_payment ─┬─ omni_shopee_wallet
           │                                                            └─ omni_shopee_invoice
           └─ omni_mrp
omni_shopee_return_mrp  = auto_install bridge (omni_shopee_payment + omni_mrp)
omni_shopee_report      = omni_shopee_payment + omni_shopee_return + omni_shopee_wallet
```

- **`omni_core` is a channel-neutral framework and must not know about Shopee.** `check_manifest.py` enforces it: no `depends` on an Enterprise module, and core does not depend on a connector. Extending core uses fields/hooks of standard models (`sale.order`, `stock.picking`, `stock.quant`...) with an `omni_` prefix so it coexists with `sale_shopee` (Enterprise, optional, interacted with only through `'shopee.shop' in self.env`).
- **Adapter pattern.** `omni_core/adapter.py::OmniAdapter` is the contract that a connector (`omni_shopee`) implements: `receive_orders`, `parse_order`, `export_inventory`... Orders from every channel are normalized per `omni_core/ORDER_CONTRACT.md`, then `omni.store._omni_create_order_from_input` builds the `sale.order`. Adding a new channel (TikTok/Lazada) = adding an adapter, not changing core.
- **Order import flow:** cron/webhook → `omni.input.record` (raw data storage) → `omni.order.state` (state-driven processing: create/post invoices, delivery) → `sale.order`; external mapping goes through `omni.external.mapping`. All background work runs through `queue_job` (channel `root.shopee`) **under the access of the user who clicked the button or the cron's user** (see the Permissions section of the README), so some crons are deliberately stopped when `env.su=True`.
- **Webhook:** `omni_core/controllers` (`WebhookBaseController`) + `omni_shopee/controllers`; `auth="public"`, HMAC over raw bytes, uniform 401, 1 MiB body limit. Details in `docs/WEBHOOK_REVIEW_B6.md`; do not loosen the "authenticate before parsing JSON" order.
- **Shopee financial chain:** `omni_shopee_return` (returns) → `omni_shopee_payment` (escrow, credit notes) → `omni_shopee_wallet` (wallet ledger, booking each transaction into payment's documents) and `omni_shopee_invoice` (fee-invoice settlement) → `omni_shopee_report` (profit and loss). A later module writes into the documents of an earlier one, never the reverse.
- **A single inventory-push path:** `omni_core` records the `omni.inventory.change`/`omni.inventory.queue` ledger, and the global cron `ir_cron_omni_inventory_dispatch` sends; the per-store button/cron only queue work. `omni_mrp` puts kits (`phantom` BoM) into the stock calculation; `omni_shopee_return_mrp` blocks the credit note when components are received short.

## Easy to trip over when changing things

- **Test-count gate:** `.github/min_tests.json` is the floor on the number of tests actually run per module (Odoo 20 counts `setUpClass`/`tearDownClass` too). Adding/removing tests changes the count → do not hand-edit this file (see AGENTS.md); CI shards by `ci_test_weights.json`.
- **Guarantee ↔ test:** renaming/removing a test cited by `docs/GUARANTEES.md` turns `check_guarantee_refs.py` red; fix the documentation at the same time. Editing `docs/GUARANTEES.md` means CI is not treated as docs-only.
- **Upgrade:** each module's `migrations/` and the `Upgrade (legacy inventory jobs)` jobs in CI check the upgrade path; changing persisted data needs a migration script + a version bump in `__manifest__.py` (`20.0.x.y.z`, author `Minh Hong`, license `OPL-1`).
- **Tests use `@tagged('post_install', '-at_install')`**; select tests by the `/<module>` tag.
- Translated strings: English source, `self.env._()`; after changing them you must re-export `i18n/<module>.pot` and update `vi.po` (details in AGENTS.md).

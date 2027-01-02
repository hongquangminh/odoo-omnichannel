# Maintainer procedures

## Test floor automation

To enable the ratchet job, create the environment `test-floor-ratchet` restricted to the `main` branch only, then configure the environment secret `TEST_FLOOR_RATCHET_TOKEN` (not a repository secret) for a bot limited to this repo with Contents: write and Pull requests: write permissions (for example a fine-grained PAT of a bot account). A separate token lets the maintenance PR run CI on its own. Make the Odoo CI checks required and require PR branches to be up to date with `main` and never grant permission to bypass branch protection. The maintenance PR is merged by a human after review (never enable GitHub auto-merge, see the Merge gate in `AGENTS.md`). Until the secret exists, CI only checks and shows the floor increase, and writes nothing to GitHub.

## Real-data scan gate (GATE-01)

GATE-01 is required only for PRs that port code, tests or fixtures from the legacy private reference codebase. An internal machine or workflow with access to the reference repository runs `.github/scripts/scan_real_data.py` automatically for those PRs. The script compares **only the added lines** of the diff against literals in the reference source, in two sets:

- **Set A (identifiers):** identifier-like strings (12+ characters of `[A-Za-z0-9_-]`, with at least one digit) present in both the diff and the source; every number of 15+ digits that does not start with the simulated prefix `990101` (order codes, transaction codes). Shop names are not caught automatically: put them in `--deny-file`.
- **Set B (wallet figures):** numbers of 4+ digits (minus a list of trivial ones) present in both the diff and the source (amounts, balances, internal reference codes), plus every value in `--deny-file`.

How to run (the reference source lives outside the repo and is never committed):

```bash
export OMNI_REAL_DATA_REPO='/path/to/reference' OMNI_REAL_DATA_REV='COMMIT_SHA'
export OMNI_REAL_DATA_PATTERN='(^|/)integration_shopee_(wallet|invoice|payment)/.*\.py$'   # source files to read
python3 .github/scripts/scan_real_data.py --base origin/main            # diff base...HEAD
python3 .github/scripts/scan_real_data.py --worktree                    # uncommitted changes vs HEAD and untracked non-ignored files
```

Options: `--deny-file` (forbidden real values, kept outside the repo), `--allow-file` (approved false positives), `--all-identifiers` (drops the has-a-digit condition, for small-fix diffs), `--show-values` (only on your own machine's terminal).

- Exit `0` means the scan completed with no hits. Exit `1` means potential real data was found. An internal result of `1` blocks the PR until the hits are investigated and resolved before merge.
- Exit `2` means the scan could not run (for example, missing source or wrong base). When the private source is unavailable to an external contributor, GitHub Actions or a bot, record “N/A here — private reference source unavailable; internal workflow will verify applicable PRs.” This status records an unrun scan. Missing access alone neither blocks merge nor requires the `manual-merge` label. If the internal scan returns `2`, fix the scan setup and rerun it for the applicable PR.
- Never include real customer data, secrets or `--show-values` output in a PR, issue or public report (see `SECURITY.md`). Share only masked results (first 2 characters, length, SHA-1).
- The report states: base, source commit, number of lines scanned, number of hits per set. A narrower scan (rewritten by hand, dropping set A or B) cannot replace this script. Changes to what the scanner checks require a reviewed script change.
- Tests for the script: `python3 .github/scripts/test_scan_real_data.py`.

## Wallet pagination on staging (#311)

Before enabling the wallet cron, use a sandbox store with synthetic transactions and the
staging app's own credentials. Keep the cron off while testing. Use the store adapter's
`get_wallet_transaction_list(start, end, page_no=n)` with UTC epoch seconds, starting
at page 1, over a fixed window of at most 14 days. Capture only the page number, item
count, boolean `more` and any rejected field name. Never record the payload or signed URL.

- Check a known quiet window. The expected page has an empty list and `more=false`.
- Check a window spanning at least three pages. Follow each nonempty page with
  `more=true` to the next page. Confirm a final `more=false` and reconcile the total
  against the sandbox ledger. A short page alone does not end the window.
- Run the wallet sync on the staging copy and check the last successful time. A malformed
  page, including an empty list with `more=true`, must leave the affected slice uncommitted
  and raise a format alert. A successful retry must include each transaction once.
  The synthetic cases in `TestWalletSyncStrict` cover these transitions.

If the service uses a different shape, keep the cron off and document the sanitized
shape in #311 before changing the parser. A mock run cannot confirm the live contract.

## Cross-module tests after an upgrade (#312)

Use a disposable database with all nine modules installed and a configured Odoo 20
addons path. Run the module update and tests in **separate processes**. A registry
reload during a combined run can leave a zero result alongside positive module stats.

```bash
set -eo pipefail
: "${TEST_DB:?Set TEST_DB to the disposable database}"
log_dir="$(mktemp -d)"
odoo -d "$TEST_DB" -u omni_shopee_invoice,omni_shopee_wallet --stop-after-init --no-http \
  --logfile="$log_dir/upgrade.log"
if grep -E '^[0-9-]+ [0-9:,]+ [0-9]+ (ERROR|CRITICAL) ' "$log_dir/upgrade.log"; then exit 1; fi
odoo -d "$TEST_DB" --test-enable --workers=0 --stop-after-init \
  --test-tags /omni_shopee_invoice:TestRefundPairsWithPhase8,/omni_shopee_wallet:TestWalletKitReturn \
  --logfile="$log_dir/tests.log"
python3 .github/scripts/check_cross_module_tests.py "$log_dir/tests.log"
grep -E 'odoo.tests.result: 0 failed, 0 error\(s\) of [1-9][0-9]* tests ' "$log_dir/tests.log"
```

The targeted run must include all three required methods without skips. Full CI checks
module floors separately. Its log gate rejects a zero summary even in a merged shard log.

## Production readiness audit

See [the repository skill](../.agents/skills/odoo-omnichannel-audit/SKILL.md).
Use a disposable Odoo 20 Community container and a separate PostgreSQL service named
`postgres` on a private Docker network. Use the pinned images, user, checkout and service
settings of the cross-module job in `.github/workflows/ci.yml`. No shop credentials are needed.
From the checkout inside the container run one of these commands.

```bash
bash .github/scripts/run_audit.sh quick
bash .github/scripts/run_audit.sh standard
```

Each invocation creates a new DB, installs all modules and prints the log path.
Discard both containers and test volumes after collecting sanitized evidence.
The local runner selects methods. CI checks the same methods in the full shard logs
after its existing result, minimum-count and cross-module checks.

| Cadence | Evidence | Responsible role |
| --- | --- | --- |
| Each code PR | Quick regression checks in both cross-module groups | Reviewer |
| Weekly | Review the latest nightly standard checks across all three groups and update #411 | QA |
| Before release | Dispatch CI on the candidate, review standard checks, then complete the deep checklist | Release lead |

Nightly and manually dispatched CI verify all referenced methods, including the quick group.
Nightly starts without templates. A manual dispatch alone does not complete a release audit.
Record SHA, run link, elapsed minutes and skipped checks. Keep the following weekly series
in #411, with unknown values marked N/A.

| Indicator | Baseline at 649d39d | Target |
| --- | --- | --- |
| Open audit P0 / P1 | 1 / 7 | 0 / 0 before release |
| Critical issues fixed on main with passing regression proof | 0 of 8 | 8 of 8 |
| Distinct guarantee methods executed without skip or failure | 208 of 208 | 100% of current proofs |
| Time from issue creation to first verified main fix, median by priority | N/A | Track weekly |
| Confirmed recurrences within 30 days of deployment | N/A | 0 |

Track #400 and #402–#408 separately from lower priorities. Check the merged SHA and
its CI before counting a fix. Record policy decisions on #404 and #405. Reconcile existing
early credits, prior COD classifications and wallet openings separately before enabling automation.

### Upgrading return and wallet checks in PR #414

1. Back up the database and filestore together. Preserve per-store daily check status,
   residual and pending counts before upgrading. Test restoration in isolation.
2. Upgrade `omni_shopee_return` to 20.0.1.0.4 and `omni_shopee_wallet` to 20.0.1.0.6
   with the matching payment code before restarting workers. Open quantity alerts put the
   corresponding returns on hold. Dismissed (archived) alerts do too, unless the return already
   has a posted credit note. A held return is released by a matching Shopee update or by an
   accountant creating the credit note. A quantity fixed before the upgrade is held until then.
   Deleted alerts cannot be reconstructed. Review those cases and posted credits with accounting.
3. For each affected store record the earliest queued dirty date. Let the wallet cron
   recompute from that date, then compare daily status, residuals and pending counts
   against the saved checks. Verify the unprocessed list agrees. Treat checks as stale
   until recomputation succeeds. Include disabled stores in the review before reactivation.
4. Verify the receipt, backlog and manual credit paths. Dismissing a reminder alone does
   not release a hold. Require matching item quantities or a reviewed manual credit.
   Confirm manual delivery-fee policy (#405) with accounting before rollout.
5. If checks diverge, pause automation. Rehearse restoring the matching code, database
   and filestore together on a copy. Reconcile intervening transactions before cutover.
   Route posted corrections through accounting.

## P&L ID capacity (#313)

Run `psql -X -v ON_ERROR_STOP=1 -f docs/deploy/check-pnl-ids.sql` with a read-only
monitoring connection to the intended database. Track the two remaining ID counts
over time and before large imports. The check uses global table maxima, including
rows outside the view. Deletions and sequence gaps can make the next ID jump.

At zero remaining, the next sequential order ID enters the wallet range or the next
wallet ID overflows signed int4 after adding the offset. Negative values indicate
a crossed boundary, not proof of an actual collision. Escalate before projected
growth consumes the remaining space. Preserve existing IDs until a migration has
been tested against saved filters, links and drill-down on a staging copy.

## Wallet sync cursor limitation

The durable wallet cursor (`last_create_time`) advances only after a sync pass is fully confirmed. A long Shopee API error or an unresolved balance mismatch therefore freezes that cursor. The confirming re-read window grows for as long as the outage lasts, and the hourly cron retries with no backoff. `ShopeeAPIError` logs a warning and sets `sync_incomplete`; it does not raise a wallet alert.

If a stored mismatch is found and that transaction later disappears from the Shopee list, the sync stays blocked. Each empty re-read increments `break_count`, logs a warning, and raises the chain-break alert after three failed runs. The operator sees that alert on the wallet sync state.

There is no operator recovery path for a disappeared mismatch today. Accepting the break is refused while `break_stored_mismatch` is set. Resetting the opening balance is refused once the store has matched, booked, or manually handled transactions. Disabling wallet sync clears the unfinished pass and leaves `break_stored_mismatch` set, so turning sync back on stays blocked.

That recovery path is an open design decision. Options, none of which are implemented here:

- a manager action that clears the mismatch after an explicit confirmation that Shopee no longer returns the transaction
- a superuser maintenance write that clears the flag and records the reason
- leaving the store blocked until Shopee returns the transaction again with the stored values

An API error recovers on the next successful read. Disabling sync or resetting the opening balance recovers an unfinished pass only when those actions are still allowed and no stored mismatch remains.

## Wallet accounting calendar lifecycle (#425)

`omni_shopee_wallet` owns the calendar stability rule for each store's wallet ledger.
Every wallet transaction stores `local_date` in the store's `shop_tz` at import time,
and daily balance checks group wallet movements by that stored date.

- **Lock boundary:** As soon as a store has a wallet checkpoint (`last_create_time`),
  an opening balance (`opening_set`), or any stored wallet transaction, changing
  `shop_tz` or moving the effective opening cut (`_shopee_wallet_start_utc()` via
  `shopee_wallet_start_date` or `orders_cut_off_datetime`) is refused. Writes that keep
  both the opening cut and zone rules unchanged (including identical aliases such as UTC and Etc/UTC) remain allowed. Multi-slice sync also
  verifies the checkpoint, opening cut and `shop_tz` before continuing the next slice.
- **Transition before any matching, booking or manual handling:** An accounting manager
  runs **Reset Opening Balance** (`action_reset_opening` on `omni.shopee.wallet.sync.state`),
  updates `shop_tz`, `orders_cut_off_datetime` or `shopee_wallet_start_date`, and runs
  the wallet sync cleanly from the new opening cut.
- **Transition after posted, matched or manually handled documents exist:**
  `action_reset_opening` refuses so posted accounting history is never destroyed.
  Keep the same store, Shop ID, journal and sync state. The unique source key
  `(store_id, transaction_id)` continues to cover both periods.

### Offline transition for an existing ledger

1. Rehearse on a restored DB and filestore. Have accounting approve the store, old and
   new zones, opening cut, UTC checkpoint H and effective time B = H minus the replay
   window (24 hours). Check the effect on orders and escrow as they share the zone.
   Complete a sync, disable wallet sync, drain jobs, stop all writers and take a backup.
   Export transaction IDs, local dates, moves, opening and running balances. Reconcile
   through H, including outstanding transfers. Stop on an unexplained discrepancy.
2. Pick H so B is after opening and falls on the same local day in both zones.
   The old calendar owns times before B. All stored rows from B through H must already
   agree with the new calendar. If they differ, resume under the old zone and choose
   another checkpoint. A change to the original opening cut requires a separate migration.
3. In an offline Odoo shell with the approved company active, supply the approved
   store database ID, new zone and H as a naive UTC datetime. For example:

   ```python
   from datetime import datetime
   store = env['omni.store'].browse(approved_store_id).exists()
   store._shopee_wallet_transition('UTC', datetime(2026, 9, 3, 9))
   ```

   Verify the calendar change in sync-state chatter, the unchanged checkpoint and the
   export above before calling `env.cr.commit()`. Roll back on error. Never reset,
   rename the shop, rewrite posted moves or advance the cursor manually.
4. Resume one sync from the existing checkpoint. Its overlap starts at B. Verify the
   source IDs appear exactly once, compare amounts, linked moves and closing balances
   across B and H, and check the next new row uses the new date rule. Daily checks
   use stored dates in both periods. Keep writers paused until accounting signs off.
   On failure stop the sync, restore the backup and replay from H under the old rules.

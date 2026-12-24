# Conventions for agents working on this repo

Condensed from Ponytail's "ladder" principle (github.com/DietrichGebert/ponytail, MIT), applied to TC (implementer), QA and SA (reviewer).

## Target version and platform

- Target **Odoo 20 only**; do not write code that is backward-compatible with Odoo 19.
- Keep it running on **Community**: do not add `depends` on an Enterprise (OEEL) module. Optional interaction with EE modules (for example `sale_shopee`) goes only through a registry check (`'shopee.shop' in self.env`), with a test that runs when that module is absent. CI runs the Community image.
- You may read Enterprise code for comparison, but do not copy OEEL code into the repo or the documentation.

## Before writing new code (TC)

Stop at the first rung that is still usable, in this order:

1. Does this feature really need to exist, or is the brief/spec already enough without it?
2. Does the repo already have it (`omni_core`, `omni_shopee`, another module)? Reuse instead of rewriting.
3. Can the standard library / an existing Odoo 20 API do it?
4. Is there an existing Odoo field or hook (`sale.order`, `stock.move`, `account.move`...) you can inherit instead of creating a new model?
5. Only when all the rungs above are exhausted, write new code — the minimum needed to satisfy the brief/spec, adding nothing the brief does not ask for.

Lazy about the solution, not lazy about reading and understanding: read the code in the changed area and the real flow before choosing a rung. See `omni_shopee_return/` for the return flow and `omni_shopee_payment/` for the payment flow.

**Never cut:** validation at trust boundaries (webhook, Shopee input), handling of data loss, security (do not expose tokens/secrets in logs or tracebacks — see the precedent in the README), and the business guarantees listed in `docs/GUARANTEES.md`.

Logic with branches, loops, or involving money or security: leave at least 1 small test, written to fail before the fix and pass after it (do not adjust expected numbers to match the result — on a discrepancy, stop and report).

When adding an Odoo test, run it on a clean DB and check `odoo.tests.stats`. A feature PR does not hand-edit `.github/min_tests.json`: CI still blocks when the number of tests actually run falls below the floor. After CI is green on `main`, the ratchet job raises the floor through a maintenance PR, using the smaller number between the two jobs that include `omni_core`. Odoo 20 statistics count `setUpClass` and `tearDownClass` too. Do not lower the floor to hide a test that was lost or did not run.

To enable the ratchet job, create the environment `test-floor-ratchet` restricted to the `main` branch only, then configure the environment secret `TEST_FLOOR_RATCHET_TOKEN` (not a repository secret) for a bot limited to this repo with Contents: write and Pull requests: write permissions (for example a fine-grained PAT of a bot account). A separate token lets the maintenance PR run CI on its own. Make the Odoo CI checks required and require PR branches to be up to date with `main`; the maintenance PR is merged by a human after review (never enable GitHub auto-merge, see the Merge gate below); do not grant permission to bypass branch protection. Until the secret exists, CI only checks and shows the floor increase, and writes nothing to GitHub.

Every report/PR ends with: what was skipped, what was not checked, what risk the reader needs to know.

Run `pre-commit install --hook-type pre-commit --hook-type commit-msg` to enable source-code checks and commit-title format checks.

## Review checklist (QA per task, SA per branch)

- Real bugs: does the test actually prove the correct behavior, or only that the code runs without error?
- Security: do tokens/secrets leak into logs, tracebacks or responses?
- Real load: does the behavior stay correct with many records / orders, not only the single case in the test?
- Missing tests: do branching logic, money and security have corresponding tests?
- Excess: is there any field, method or abstraction the brief did not ask for?
- Each finding records: what the code is doing, what the problem is, how to fix it, and the consequence of skipping it.

SA adds a whole-repo perspective when cross-reviewing: map the entry points / data flows first, and rank issues by priority instead of listing them in isolation.

## Source language and translations

- User-visible strings in Python, XML and module descriptions use English as the source.
  Python messages use `self.env._()`; constants or plain-Python code use
  `LazyTranslate(__name__)` and are translated with the caller's environment at display time.
- Use named parameters when a message has several parameters; do not interpolate before translating.
  Technical logs use English and do not need to go into the translation.
- When you add or change a string, re-export `i18n/<module>.pot` with `odoo i18n export`
  on a DB with the module installed/updated, fully update `i18n/vi.po`, and keep placeholders intact.
  Do not use a translated string as a business key; when looking for an old warning, consider every enabled language.
- Run `.github/scripts/check_i18n.py`, the `omni_i18n` acceptance test with `lang=vi_VN`,
  and the module test suite on a clean DB. Raise the test gate according to the actual statistics.

## PR and commit title convention

- Use Conventional Commits for the PR title, commit title and squash-merge commit title. Format `<type>: <short description>` or `<type>(<scope>): <short description>`.
- Use `feat:` for features, `fix:` for bug fixes, `chore:` for maintenance, `test:` for test changes and `docs:` for documentation.
- Examples `fix(core): batch inventory mapping lookups` and `docs: document commit rules`. On a squash merge, keep the PR title that already follows this format.

## Merge gate (added 2026-12-02)

A PR may be merged only when all of the following hold, even with manual approval:

1. CI is green on all **6/6 required jobs** (`SUCCESS`) for the exact head SHA: `Detect documentation-only change`, `lint`, the three `Tests (...)` jobs and `Upgrade (legacy inventory jobs)`. Any PR that changes code, or whose docs-only status is not proven at that head SHA, must show 6/6. A skipped job never counts as green for such a PR. Match the CI run to the PR head SHA. The workflow checks out GitHub’s synthetic merge commit, whose second parent is that head.
2. An independent QA run PASSed on that same head SHA, unless the PR is docs-only.
3. Every blocking review item from DevOps / SA / DA is closed with a commit that proves the fix at the current head SHA. CI being green or a manual approval does not substitute for that proof.
4. No in-flight fix plan covers the same scope.

**Docs-only exception.** Only the four test/upgrade jobs — the three `Tests (...)` jobs and `Upgrade (legacy inventory jobs)` — may be skipped, recorded as `N/A (skipped)`. That requires, at the same head SHA, that `Detect documentation-only change` succeeded with `docs_only=true`, that `lint` succeeded, and that the PR touches no code and no `.github/workflows/`. When all of that holds, items 1 (per this CI docs-only rule), 3 and 4 apply and the QA line is recorded as `N/A (docs-only)`. If any part does not hold, the PR is treated as a code PR and needs 6/6.

**Before merging.** Immediately before merging, re-read the head SHA and PR state, the CI status at that head, and every review and blocking comment — a new blocking review can appear even when the head SHA has not changed. The PR must be `OPEN`, not `Draft`, target `main`, and be `MERGEABLE` with `CLEAN` merge status. If the head SHA changed since the review, review again from scratch. Merge with `--match-head-commit <reviewed SHA>` so GitHub rejects a changed head. Never enable GitHub auto-merge: it can merge before the independent QA check and the work log are verified.

**Manual approval is required** when the PR touches `.github/workflows/` or CI/CD permissions or security, touches `AGENTS.md` or `CLAUDE.md` (including this Merge gate section), deletes more than 500 lines of production code, or carries `manual-merge`, `do-not-merge` or `breaking`. DevOps never auto-merges those, even when the PR qualifies as docs-only. Production code means every file outside any `tests/` directory and outside `docs/`, excluding `*.md` files.

**When a blocking item is open**, DevOps comments `BLOCKED: unresolved blocking review item <n>` with the missing evidence and does not merge. Items are numbered and kept stable across reviews; an item without a number gets one plus a link to the original comment.

**After merging** (not a pre-merge condition): verify the PR is `MERGED`, record the merge commit on `main`, and compare the tree of that merge commit with the expected tree built by applying the reviewed head PR's changes onto the merge commit's first parent (`<merge_commit>^1`). Record both tree SHAs and the comparison result — match or mismatch — and state it if they differ. Then report the CI run on `main` per job.

## Real-data scan gate (GATE-01)

GATE-01 is required only for PRs that port code, tests or fixtures from the legacy private reference codebase. An internal machine or workflow with access to the reference repository runs `.github/scripts/scan_real_data.py` automatically for those PRs. The script compares **only the added lines** of the diff against literals in the reference source, in two sets:

- **Set A (identifiers):** identifier-like strings (12+ characters of `[A-Za-z0-9_-]`, with at least one digit) present in both the diff and the source; every number of 15+ digits that does not start with the simulated prefix `990101` (order codes, transaction codes). Shop names are not caught automatically: put them in `--deny-file`.
- **Set B (wallet figures):** numbers of 4+ digits (minus a list of trivial ones) present in both the diff and the source (amounts, balances, internal reference codes), plus every value in `--deny-file`.

How to run (the reference source lives outside the repo and is never committed):

```bash
export OMNI_REAL_DATA_REPO=<path to the source repo> OMNI_REAL_DATA_REV=<commit>
export OMNI_REAL_DATA_PATTERN='(^|/)integration_shopee_(wallet|invoice|payment)/.*\.py$'   # source files to read
python3 .github/scripts/scan_real_data.py --base origin/main            # diff base...HEAD
python3 .github/scripts/scan_real_data.py --worktree                    # uncommitted changes
```

Options: `--deny-file` (forbidden real values, kept outside the repo), `--allow-file` (approved false positives), `--all-identifiers` (drops the has-a-digit condition, for small-fix diffs), `--show-values` (only on your own machine's terminal).

- Exit `0` means the scan completed with no hits. Exit `1` means potential real data was found. An internal result of `1` blocks the PR until the hits are investigated and resolved before merge.
- Exit `2` means the scan could not run (for example, missing source or wrong base). When the private source is unavailable to an external contributor, GitHub Actions or a bot, record “N/A here — private reference source unavailable; internal workflow will verify applicable PRs.” This status records an unrun scan. Missing access alone neither blocks merge nor requires the `manual-merge` label. If the internal scan returns `2`, fix the scan setup and rerun it for the applicable PR.
- Never include real customer data, secrets or `--show-values` output in a PR, issue or public report (see `SECURITY.md`). Share only masked results (first 2 characters, length, SHA-1).
- The report states: base, source commit, number of lines scanned, number of hits per set. A narrower scan (rewritten by hand, dropping set A or B) cannot replace this script. Changes to what the scanner checks require a reviewed script change.
- Tests for the script: `python3 .github/scripts/test_scan_real_data.py`.

## Code Review Rules

Every reviewer, human or agent, checks these groups and names the group in each finding. Security is a separate pass that follows `SECURITY.md`.

| Group | What to check |
| --- | --- |
| Business logic | Wrong workflow, wrong transaction state, wrong accounting effect |
| Odoo ORM | N+1 queries, loops over search, wrong API use (`write` vs `sudo`, computed fields, prefetch) |
| Multi-company | Cross-company leakage, wrong `company_id`, missing company filter |
| Data integrity | Duplicates, lost writes, partial transactions, missing constraints |
| API integration | Timeout, retry and backoff, rate limit, idempotency, pagination, error mapping |
| Concurrency | Race conditions, missing or misordered locks, `NOWAIT` handling |
| Compatibility | Breaking changes, migrations, version bump, upgrade path |
| Automated testing | Missing tests for important business rules, tests that only pass with mocks |
| Architecture | Violates agreed module boundaries and layering, core left untouched |
| Acceptance criteria | Matches the GitHub issue; when context is missing, say so instead of guessing |

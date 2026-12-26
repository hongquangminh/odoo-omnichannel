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

---
name: odoo-omnichannel-audit
description: Use when reviewing an odoo-omnichannel PR, weekly audit, or Shopee production release on Odoo 20, especially after changes to invoices, stock, returns, COD or wallet matching.
---

# Odoo Omnichannel audit

Read AGENTS.md, SECURITY.md and docs/MAINTENANCE.md. Record the target SHA, dirty files,
base and real CI head. Never combine evidence from different revisions for sign-off.

- PR (quick). Trace changed methods from webhook, cron or operator through queue, transaction
  and retry. Check money signs, rounding, company boundaries, replay, partial payloads and locks.
  Inspect the audit counts in both cross-module groups. Reproduce locally with
  `bash .github/scripts/run_audit.sh quick` inside the isolated CI environment.
- Weekly (standard). Review all three sharded groups of the latest scheduled CI for one SHA.
  Require every distinct proof in docs/GUARANTEES.md. Locally use
  `bash .github/scripts/run_audit.sh standard`. Compare weekly indicators per MAINTENANCE.md.
- Release (deep). Include standard, full CI, upgrades, independent QA and a restore drill.
  Replay out-of-order events, concurrent settlement cancellation, two companies, multiple shops
  and the actual cutover boundary on synthetic data. Record load, p95, throughput, DB and
  filestore consistency and restore times. State EE and sandbox gaps. Hold for unresolved P0/P1.

For every change require a failing reproduction on the base, a passing test on the candidate
and a neighboring control. Check actual Odoo result, module stats and missing/skipped methods.
A green total alone is insufficient. Keep test floors intact. Record hypotheses separately
from verified impact. Require accounting review of policy changes. Check historical exposure
separately. Never publish private evidence, merge, reset a live wallet or change shop settings
as part of an audit.

Report scope, evidence by SHA, issue links, priority, owner role, release decision,
skips, unchecked items and residual risk. Deduplicate against #397 and #411.

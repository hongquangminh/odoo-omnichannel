#!/bin/bash
# Download is done by the caller. This merges the shard logs and runs the
# same log gates as the single job used to run. A missing log fails the job.
set -euo pipefail

if [ "$#" -lt 3 ] || [ "$#" -gt 5 ]; then
  echo "Usage: $0 <log dir> <merged log> <modules> [cross] [expected logs]" >&2
  exit 2
fi

log_dir="$1"
merged="$2"
modules="$3"
cross="${4:-false}"
expected="${5:-2}"
status=0

logs=()
while IFS= read -r line; do
  logs+=("$line")
done < <(find "$log_dir" -name odoo.log | sort)
if [ "${#logs[@]}" -ne "$expected" ]; then
  echo "Expected ${expected} Odoo logs in ${log_dir}, found ${#logs[@]}" >&2
  exit 1
fi

# Keep merging for diagnostics, but require a complete result from each shard.
for log in "${logs[@]}"; do
  if ! grep -Eq ' odoo\.tests\.result: 0 failed, 0 error\(s\) of [1-9][0-9]* tests( |$)' "$log"; then
    echo "Missing successful Odoo summary in $log" >&2
    status=1
  fi
done
python3 .github/scripts/merge_odoo_logs.py "$merged" "${logs[@]}"
# shellcheck disable=SC2086
python3 .github/scripts/check_odoo_log.py "$merged" ${modules//,/ } || status=1
if [ "$cross" = true ]; then
  python3 .github/scripts/check_cross_module_tests.py "$merged" || status=1
fi
# Nightly and release runs cover every documented proof. Quick proofs span the two cross-module groups.
mode=quick
case "${GITHUB_EVENT_NAME:-}" in
  schedule|workflow_dispatch) mode=standard ;;
esac
if [[ "$mode" = standard || "$modules" != omni_shopee ]]; then
  python3 .github/scripts/audit_proofs.py "$mode" --modules "$modules" --log "$merged" || status=1
fi
exit "$status"

#!/bin/bash
# Run one disjoint part of a module set. The parts together match the previous
# single --test-tags /module list; none of them is a coverage sample.
set -euo pipefail

if [ "$#" -lt 3 ] || [ "$#" -gt 5 ]; then
  echo "Usage: $0 <part> <modules> <install> [parts] [weights]" >&2
  exit 2
fi

part="$1"
modules="$2"
install="$3"
parts="${4:-2}"
weights="${5:-}"
root="${GITHUB_WORKSPACE}/odoo-omnichannel"
tag_args=(tags --root "$root" --modules "$modules" --part "$part" --parts "$parts")
if [ -n "$weights" ]; then
  tag_args+=(--weights "$root/$weights")
fi
tags="$(python3 "$root/.github/scripts/ci_shard_tags.py" "${tag_args[@]}")"

bash "$root/.github/scripts/load_template_db.sh" "omni_test_${part}" all

exec odoo \
  --db_host=postgres --db_user=odoo -d "omni_test_${part}" \
  --addons-path="/usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue,${root}" \
  -i "$install" \
  --test-enable --test-tags "$tags" \
  --without-demo=True --stop-after-init \
  --workers=0 --logfile=/tmp/odoo.log

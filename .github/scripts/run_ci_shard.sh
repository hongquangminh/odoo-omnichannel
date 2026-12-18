#!/bin/bash
# Run one disjoint half of a module set. Part 0 and part 1 together match the
# previous single --test-tags /module list; neither half is a coverage sample.
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "Usage: $0 <part> <modules> <install>" >&2
  exit 2
fi

part="$1"
modules="$2"
install="$3"
root="${GITHUB_WORKSPACE}/odoo-omnichannel"
tags="$(python3 "$root/.github/scripts/ci_shard_tags.py" tags --root "$root" --modules "$modules" --part "$part")"

exec odoo \
  --db_host=postgres --db_user=odoo -d "omni_test_${part}" \
  --addons-path="/usr/lib/python3/dist-packages/odoo/addons,${GITHUB_WORKSPACE}/oca-queue,${root}" \
  -i "$install" \
  --test-enable --test-tags "$tags" \
  --without-demo=True --stop-after-init \
  --workers=0 --logfile=/tmp/odoo.log

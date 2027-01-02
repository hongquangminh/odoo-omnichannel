#!/bin/bash
# From the repo root in the disposable CI container with the postgres service.
set -euo pipefail
mode=${1:-quick}
python3 .github/scripts/test_audit_proofs.py
python3 .github/scripts/check_guarantee_refs.py
tags=$(python3 .github/scripts/audit_proofs.py "$mode")
db="audit_${mode}_${RANDOM}_${RANDOM}"
log="/tmp/$db.log"
echo "DB $db, log $log"
modules=$(sed -n 's/^  OMNI_ALL_MODULES: //p' .github/workflows/ci.yml)
test -n "$modules"
bash .github/scripts/load_template_db.sh "$db" all
odoo --db_host postgres --db_user odoo -d "$db" \
  --addons-path="/usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue,$PWD" \
  -i "$modules" --without-demo=True --test-enable --test-tags "$tags" \
  --workers=0 --stop-after-init --logfile="$log" || { tail -80 "$log"; exit 1; }
grep 'odoo.tests.stats: omni_' "$log"
python3 .github/scripts/audit_proofs.py "$mode" --log "$log"

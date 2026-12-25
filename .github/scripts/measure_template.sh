#!/bin/bash
# Temporary. Same shard on a full install (A) and on a restored dependency database (B).
set -euo pipefail
root="$GITHUB_WORKSPACE/odoo-omnichannel"
export PGHOST=postgres PGUSER=odoo
db="omni_test_$PART"
odoo -d deps --db_host=postgres --db_user=odoo --addons-path="/usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue,$root" \
  -i queue_job,sale_stock,stock_delivery,account,mail,mail_tracking,mrp,sale_mrp --without-demo=True --stop-after-init --workers=0 --no-http --logfile=/tmp/deps.log
psql -d postgres -c "select datname,datcollate from pg_database"
pg_dump -Fc deps > /tmp/deps.dump
fs=$(dirname "$(find / -type d -path "*filestore/deps" 2>/dev/null | head -1)")
for i in 1 2 3; do
  for mode in $MODES; do
    s=$(date +%s); rc=0; rm -f /tmp/odoo.log; dropdb --if-exists --force "$db"; rm -rf "$fs/$db"
    if [ $mode != A ]; then
      createdb -T template0 -E UTF8 --lc-collate=C "$db"
      pg_restore -j 4 -d "$db" /tmp/deps.dump 2>/tmp/err || true
      grep error: /tmp/err | grep -v transaction_timeout || true
      [ $mode = C ] || vacuumdb -q --analyze-only -j 4 "$db"; cp -r "$fs/deps" "$fs/$db"
    fi
    r=$(( $(date +%s)-s ))
    bash "$root/.github/scripts/run_ci_shard.sh" "$PART" "$MODULES" "$OMNI_ALL_MODULES" "$PARTS" $W || rc=$?
    echo "TPLTEST part=$PART i=$i mode=$mode rc=$rc restore=$r seconds=$(( $(date +%s)-s ))"
    python3 -I "$root/.github/scripts/measure_log.py" /tmp/odoo.log "$i$mode" | grep -E 'STAT|PHASE|FAILED|^F |    '
  done
done

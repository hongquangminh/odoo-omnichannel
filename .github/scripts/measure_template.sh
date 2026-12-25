#!/bin/bash
# Temporary. Time a restored dependency database against a full install.
set -euo pipefail
root="$GITHUB_WORKSPACE/odoo-omnichannel"
common=(--db_host=postgres --db_user=odoo --addons-path="/usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue,$root" --without-demo=True --stop-after-init --workers=0 --no-http)
mods() { psql -h postgres -U odoo -d "$1" -Atc "select name from ir_module_module where state='installed' order by 1"; }
for r in 1 2 3; do
  s=$(date +%s); odoo -d "full$r" "${common[@]}" -i "$OMNI_ALL_MODULES" --logfile=/tmp/full$r.log; echo "TPL r=$r full_install=$(( $(date +%s)-s ))"
  s=$(date +%s); odoo -d "deps$r" "${common[@]}" -i queue_job,sale_stock,stock_delivery,account,mail,mail_tracking,mrp,sale_mrp --logfile=/tmp/deps$r.log; echo "TPL r=$r deps_install=$(( $(date +%s)-s ))"
  pg_dump -h postgres -U odoo -Fc "deps$r" > /tmp/deps$r.dump; ls -l /tmp/deps$r.dump
  s=$(date +%s.%N); createdb -h postgres -U odoo "tpl$r"; pg_restore -h postgres -U odoo -j 4 -d "tpl$r" /tmp/deps$r.dump 2>/tmp/restore.err || true; grep error: /tmp/restore.err | grep -v transaction_timeout || true; echo "TPL r=$r restore=$(python3 -c "import time;print(round(time.time()-$s,1))")"
  fs=$(dirname "$(find / -type d -path "*filestore/deps$r" 2>/dev/null | head -1)"); du -sh "$fs/deps$r"; cp -r "$fs/deps$r" "$fs/tpl$r"
  s=$(date +%s); odoo -d "tpl$r" "${common[@]}" -i "$OMNI_ALL_MODULES" --logfile=/tmp/tpl$r.log; echo "TPL r=$r omni_install_on_restore=$(( $(date +%s)-s ))"
  diff <(mods "full$r") <(mods "tpl$r") && echo "TPL r=$r same_modules=yes count=$(mods "tpl$r" | wc -l)"
  grep -cE ' (ERROR|CRITICAL) ' /tmp/tpl$r.log || true
done
for p in 0 1 2; do
  s=$(date +%s); createdb -h postgres -U odoo omni_test_$p; pg_restore -h postgres -U odoo -j 4 -d omni_test_$p /tmp/deps1.dump 2>/dev/null || true; cp -r "$fs/deps1" "$fs/omni_test_$p"
  rm -f /tmp/odoo.log; rc=0; bash "$root/.github/scripts/run_ci_shard.sh" $p omni_shopee "$OMNI_ALL_MODULES" 3 || rc=$?
  echo "TPLTEST part=$p rc=$rc seconds=$(( $(date +%s)-s ))"
  python3 -I "$root/.github/scripts/measure_log.py" /tmp/odoo.log tpl | grep -E 'STAT|PHASE|FAILED|    '
done

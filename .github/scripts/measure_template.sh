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
  s=$(date +%s.%N); createdb -h postgres -U odoo "tpl$r"; pg_restore -h postgres -U odoo -j 4 -d "tpl$r" /tmp/deps$r.dump; echo "TPL r=$r restore=$(python3 -c "import time;print(round(time.time()-$s,1))")"
  s=$(date +%s); odoo -d "tpl$r" "${common[@]}" -i "$OMNI_ALL_MODULES" --logfile=/tmp/tpl$r.log; echo "TPL r=$r omni_install_on_restore=$(( $(date +%s)-s ))"
  diff <(mods "full$r") <(mods "tpl$r") && echo "TPL r=$r same_modules=yes count=$(mods "tpl$r" | wc -l)"
  grep -cE ' (ERROR|CRITICAL) ' /tmp/tpl$r.log || true
done

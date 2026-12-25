#!/bin/bash
# Temporary. Runs one CI shard repeatedly on fresh databases and prints timings.
set -uo pipefail
here="$GITHUB_WORKSPACE/odoo-omnichannel/.github/scripts"
nproc
failed=0
for i in 1 2 3 4 5 6 7 8 9 10; do
  mode=normal; export OMNI_FUZZ_RUNS=25; pids=()
  case $i in
    7|8) mode=fuzz200; export OMNI_FUZZ_RUNS=200 ;;
    9|10) mode=cpuload
      for _ in 1 2 3 4; do (while :; do :; done) & pids+=($!); done ;;
  esac
  rm -f /tmp/odoo.log
  start=$(date +%s); rc=0
  if [ "$GROUP" = standalone ]; then
    odoo --db_host=postgres --db_user=odoo -d omni_test \
      --addons-path=/usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue,$GITHUB_WORKSPACE/odoo-omnichannel \
      -i omni_core --test-enable --test-tags /omni_core --without-demo=True --stop-after-init \
      --workers=0 --logfile=/tmp/odoo.log || rc=$?
    db=omni_test
  else
    w=(); [ "$GROUP" = shopee ] || w=(.github/ci_test_weights.json)
    bash "$here/run_ci_shard.sh" "$PART" "$MODULES" "$OMNI_ALL_MODULES" "$PARTS" "${w[@]}" || rc=$?
    db="omni_test_${PART}"
  fi
  echo "ITER group=$GROUP part=$PART i=$i mode=$mode rc=$rc seconds=$(( $(date +%s)-start ))"
  [ "$rc" = 0 ] || failed=1
  python3 -I "$here/measure_log.py" /tmp/odoo.log "$i"
  for p in "${pids[@]}"; do kill "$p"; done
  dropdb -h postgres -U odoo --force "$db"
done
exit $failed

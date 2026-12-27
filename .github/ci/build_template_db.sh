#!/bin/bash
# Build the template databases stored in the CI image. Runs as root in Dockerfile.
set -euo pipefail

out="$1"
core=queue_job,sale_stock,stock_delivery,account,mail,mail_tracking
addons=/usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue
data="$(mktemp -d)"
export PGHOST=/var/run/postgresql

mkdir -p "$out"
pg_ctlcluster 16 main start
su postgres -c 'createuser --superuser root'

build() {
  odoo -d "$1" --db_host="$PGHOST" --db_user=root --data-dir="$data" --addons-path="$addons" \
    -i "$2" --without-demo=True --stop-after-init --workers=0 --no-http
  # Odoo exits 0 when it skips an unknown module, so check what was installed.
  missing="$(comm -23 <(tr ',' '\n' <<< "$2" | sort) \
    <(psql -d "$1" -Atc "SELECT name FROM ir_module_module WHERE state = 'installed'" | sort))"
  if [ -n "$missing" ]; then
    echo "Not installed in template $1: $missing" >&2
    exit 1
  fi
  odoo db --db_host "$PGHOST" --db_user root --data-dir "$data" --addons-path "$addons" \
    dump "$1" "$out/$1.zip"
}

# omni_core alone must be tested without the MRP modules, so it has its own template.
build core "$core"
build all "$core,mrp,sale_mrp"
pg_ctlcluster 16 main stop
chmod -R a+rX "$out"
ls -l "$out"

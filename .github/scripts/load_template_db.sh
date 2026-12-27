#!/bin/bash
# Create a test database from a template in the CI image (see .github/ci/Dockerfile).
# The nightly run skips this, so a full install from an empty database stays tested.
set -euo pipefail

database="$1"
template="$2"

if [ "${GITHUB_EVENT_NAME:-}" = schedule ]; then
  echo "Nightly run: installing every module from an empty database."
  exit 0
fi
odoo db --db_host postgres --db_user odoo \
  --addons-path /usr/lib/python3/dist-packages/odoo/addons,/opt/oca-queue \
  load "$database" "/opt/ci-template/${template}.zip"

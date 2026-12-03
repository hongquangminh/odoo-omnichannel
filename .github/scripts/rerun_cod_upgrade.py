"""Run the COD-01 migrations a second time on the upgraded database (odoo shell, new code).

``OMNI_REPO`` is the checkout of the modules. The migrations must find nothing left to do and change nothing.
"""
import importlib.util
import os
from pathlib import Path

env = globals()["env"]
repo = Path(os.environ["OMNI_REPO"])
MIGRATIONS = (
    repo / "omni_shopee_payment/migrations/20.0.1.1.0/post-backfill-payment-type.py",
    repo / "omni_shopee_wallet/migrations/20.0.1.0.2/post-failed-delivery-cod-status.py",
)
before = env["sale.order"].sudo().search_read([], ["omni_payment_type", "omni_cod_status", "write_date"], order="id")
activities = env["mail.activity"].sudo().search_count([])
for index, path in enumerate(MIGRATIONS):
    spec = importlib.util.spec_from_file_location(f"cod_upgrade_rerun_{index}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.migrate(env.cr, "20.0.1.0.0")
env.cr.commit()
env.invalidate_all()
after = env["sale.order"].sudo().search_read([], ["omni_payment_type", "omni_cod_status", "write_date"], order="id")
assert before == after, "a second run changed orders"
assert env["mail.activity"].sudo().search_count([]) == activities, "a second run raised an alert"
print("COD-01 migrations are idempotent")

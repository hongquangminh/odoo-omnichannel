"""Seed the pre-dispatcher database via odoo shell."""
env = globals()["env"]

stores = env["omni.store"]
store = stores.create({
    "name": "Inventory upgrade enabled", "channel": "none", "state": "active",
    "inventory_export_enabled": True,
})
stores.create({"name": "Inventory upgrade disabled", "channel": "none", "state": "active"})

jobs = {
    "upgrade-parent": store.with_delay(identity_key="upgrade-parent")._omni_export_inventory_job(),
    "upgrade-chunk": store.with_delay(identity_key="upgrade-chunk")._omni_export_inventory_chunk_job([1]),
    "upgrade-retry": store.with_delay(identity_key="upgrade-retry")._omni_export_inventory_retry_job(1),
    "upgrade-unrelated": store.with_delay(identity_key="upgrade-unrelated")._omni_export_inventory_cron(),
}
assert all(job.db_record().state == "pending" for job in jobs.values())
env.cr.commit()

"""Check the inventory upgrade on the seeded database via odoo shell."""
env = globals()["env"]

jobs = env["queue.job"].search([("identity_key", "=like", "upgrade-%")])
assert {job.identity_key: job.state for job in jobs} == {
    "upgrade-parent": "cancelled",
    "upgrade-chunk": "cancelled",
    "upgrade-retry": "cancelled",
    "upgrade-unrelated": "pending",
}
assert all(jobs.filtered(lambda job: job.state == "cancelled").mapped("date_cancelled"))
stores = env["omni.store"]
assert stores.search([("name", "=", "Inventory upgrade enabled")]).inventory_full_sync_requested_at
assert not stores.search([("name", "=", "Inventory upgrade disabled")]).inventory_full_sync_requested_at

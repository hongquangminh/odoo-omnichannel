# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Replace outstanding legacy inventory push jobs with dispatcher full syncs."""


def migrate(cr, version):
    """Retire only the obsolete inventory tasks and refresh eligible stores."""
    if not version:
        return
    # The legacy jobs were independent, and loading one can resolve a method that no longer exists.
    cr.execute("""
        UPDATE queue_job
           SET state = 'cancelled', date_cancelled = now() AT TIME ZONE 'UTC',
               result = 'Superseded by the Omnichannel inventory dispatcher.'
         WHERE model_name = 'omni.store'
           AND method_name IN (
               '_omni_export_inventory_job', '_omni_export_inventory_chunk_job', '_omni_export_inventory_retry_job'
           )
           AND state IN ('wait_dependencies', 'pending', 'enqueued', 'started', 'failed')
    """)
    cr.execute("""
        UPDATE omni_store AS store
           SET inventory_full_sync_requested_at = now() AT TIME ZONE 'UTC'
          FROM ir_cron AS cron
         WHERE store.inventory_cron_id = cron.id
           AND cron.active
           AND store.state = 'active'
           AND store.inventory_full_sync_requested_at IS NULL
    """)

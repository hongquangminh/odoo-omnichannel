# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Mark the chain breaks recorded before the upgrade as not classified yet.

Before this version the sync state did not say whether a break came from a stored transaction that Shopee returns
differently (never acceptable) or from a plain balance gap (acceptable). Such a record would look like a plain gap
and a manager could accept it, closing the alert, before the first sync after the upgrade has told them apart.
The flag blocks the acceptance; the next synchronization reads the break again and clears it.
"""


def migrate(cr, version):
    """Idempotent: only breaks still open are marked, and the sync clears the mark on its next read."""
    cr.execute(
        """
        UPDATE omni_shopee_wallet_sync_state
           SET break_unclassified = TRUE
         WHERE COALESCE(break_tx_ref, '') <> ''
           AND break_stored_mismatch IS NOT TRUE
        """)

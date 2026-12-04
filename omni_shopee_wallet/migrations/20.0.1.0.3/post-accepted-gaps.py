# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Preserve existing wallet approvals without inferring a gap or approver from free text."""


def migrate(cr, version):
    """Backfill each legacy approval once and require a fresh read for breaks without a snapshot."""
    if not version:
        return
    cr.execute("""
        INSERT INTO omni_shopee_wallet_accepted_gap
            (store_id, transaction_id, sync_state_id, reason, company_id, break_type, amount, current_balance)
        SELECT tx.store_id, tx.transaction_id, state.id, tx.chain_break_note, store.company_id,
               'balance_gap', tx.amount, tx.current_balance
          FROM omni_shopee_wallet_transaction tx
          JOIN omni_store store ON store.id = tx.store_id
          LEFT JOIN omni_shopee_wallet_sync_state state ON state.store_id = tx.store_id
         WHERE tx.chain_break_note ~ '[^[:space:]]'
        ON CONFLICT (store_id, transaction_id) DO NOTHING
    """)
    cr.execute("""
        UPDATE omni_shopee_wallet_sync_state
           SET break_unclassified = TRUE, break_accepted_note = NULL
         WHERE COALESCE(break_tx_ref, '') <> ''
           AND break_stored_mismatch IS NOT TRUE
           AND break_snapshot IS NULL
    """)

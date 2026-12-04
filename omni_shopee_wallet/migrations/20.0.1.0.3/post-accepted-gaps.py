# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Preserve existing wallet approvals without inferring a gap or approver from free text."""


def migrate(cr, version):
    """Backfill each legacy approval once and require a fresh read for breaks without a snapshot.

    Two kinds of approval exist before this version: the note on a stored ledger line, and an approval that is
    still waiting for the next sync (the reason and transaction ID on the sync state, with nothing on any line
    yet). The second kind is copied first, so it is not lost when the break sits on a stored transaction without
    a note, or on a transaction that is not stored yet (its amounts are then unknown and are not compared).
    Neither kind gets an approver or a gap: the stored-values check of the sync still runs before any approval.
    """
    if not version:
        return
    cr.execute("""
        INSERT INTO omni_shopee_wallet_accepted_gap
            (store_id, transaction_id, sync_state_id, reason, company_id, break_type, amount, current_balance)
        SELECT state.store_id, state.break_tx_ref, state.id, state.break_accepted_note, store.company_id,
               'balance_gap', tx.amount, tx.current_balance
          FROM omni_shopee_wallet_sync_state state
          JOIN omni_store store ON store.id = state.store_id
          LEFT JOIN omni_shopee_wallet_transaction tx
                 ON tx.store_id = state.store_id AND tx.transaction_id = state.break_tx_ref
         WHERE COALESCE(state.break_tx_ref, '') <> ''
           AND state.break_accepted_note ~ '[^[:space:]]'
           AND state.break_stored_mismatch IS NOT TRUE
        ON CONFLICT (store_id, transaction_id) DO NOTHING
    """)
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
           SET break_unclassified = TRUE
         WHERE COALESCE(break_tx_ref, '') <> ''
           AND break_stored_mismatch IS NOT TRUE
           AND break_snapshot IS NULL
    """)

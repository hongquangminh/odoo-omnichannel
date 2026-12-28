-- Run with a read-only monitoring role. Check the source tables even if the view already overflows.
-- Keep the offset in sync with WALLET_ROW_OFFSET in omni_shopee_pnl_report.py.
WITH limits AS (
    SELECT 1073741824::bigint AS wallet_offset, 2147483647::bigint AS max_int4
), high_water AS (
    SELECT COALESCE((SELECT max(id) FROM sale_order), 0) AS order_id,
           COALESCE((SELECT max(id) FROM omni_shopee_wallet_transaction), 0) AS wallet_id
)
SELECT order_id AS max_order_id,
       wallet_id AS max_wallet_id,
       wallet_offset - order_id AS order_ids_remaining,
       max_int4 - wallet_offset - wallet_id AS wallet_ids_remaining
FROM high_water CROSS JOIN limits;

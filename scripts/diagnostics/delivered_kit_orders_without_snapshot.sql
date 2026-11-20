-- One row per affected original order. An empty array means no Omnichannel return order.
WITH affected_orders AS (
    SELECT DISTINCT line.order_id
      FROM sale_order_line AS line
      JOIN sale_order AS original ON original.id = line.order_id
     WHERE original.omni_is_return IS NOT TRUE
       AND (
           COALESCE(jsonb_typeof(line.omni_kit_recipe -> 'components'), '') <> 'object'
           OR line.omni_kit_recipe -> 'components' = '{}'::jsonb
       )
       AND EXISTS (
           SELECT 1
             FROM stock_move AS move
             JOIN stock_location AS destination ON destination.id = move.location_dest_id
            WHERE move.sale_line_id = line.id
              AND move.bom_line_id IS NOT NULL
              AND move.state = 'done'
              AND move.quantity > 0
              AND destination.usage = 'customer'
       )
)
SELECT count(*) OVER () AS affected_order_count,
       original.id AS order_id,
       original.name AS order_name,
       original.company_id,
       COALESCE(returns.statuses, '[]'::jsonb) AS return_statuses
  FROM affected_orders AS affected
  JOIN sale_order AS original ON original.id = affected.order_id
  LEFT JOIN LATERAL (
       SELECT jsonb_agg(jsonb_build_object(
                  'id', returned.id,
                  'name', returned.name,
                  'odoo_state', returned.state,
                  'shopee_status', returned.omni_shopee_return_status
              ) ORDER BY returned.id) AS statuses
         FROM sale_order AS returned
        WHERE returned.omni_return_origin_id = original.id
          AND returned.omni_is_return IS TRUE
  ) AS returns ON TRUE
 ORDER BY original.company_id, original.id;

# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,import-error,no-name-in-module
"""Profit and loss of the Shopee stores: one row per sold order, from a PostgreSQL view."""
from odoo import fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL
from odoo.tools.sql import create_index, drop_view_if_exists

from odoo.addons.omni_core.models.sale_order import OMNI_PAYMENT_TYPES
from odoo.addons.omni_shopee_payment.const import COD_STATUSES, ESCROW_STATES
from odoo.addons.omni_shopee_wallet.const import T_ADJ_CENTER, T_FSF, T_RETURN_COMP

# Wallet rows that are not linked to a sold order get an id above any order id, so both kinds share one id space.
WALLET_ROW_OFFSET = 2 ** 30

# One query, one pass. Every detail table is summed in its own CTE with a GROUP BY and only then joined one to one
# to the order, so no join can multiply a row and no total is built in Python.
#
# Anti double counting (spec 1.4): escrow fee lines are the only source of marketplace fees (never the monthly fee
# invoice); returns come from the return orders only (never escrow ``seller_return_refund`` or the wallet claw-back);
# the wallet contributes only FSF, positive adjustment and return compensation (never ESCROW_VERIFIED_*, WITHDRAWAL_*,
# rows before the opening date or skipped rows); ``omni.shopee.escrow.cost_of_goods_sold`` is Shopee's goods value,
# not the stock cost, and is never read.
REPORT_QUERY = """
WITH orders AS (
    SELECT so.id AS order_id, so.company_id, so.omni_store_id AS store_id, so.date_order,
           so.omni_payment_type, so.omni_cod_status, st.discount_product_id,
           COALESCE(NULLIF(st.shop_tz, ''), 'UTC') AS tz
      FROM sale_order so
      JOIN omni_store st ON st.id = so.omni_store_id
     WHERE so.state = 'sale' AND NOT COALESCE(so.omni_is_return, FALSE) AND st.channel = 'shopee'
),
lines AS (
    SELECT sol.order_id,
           SUM(sol.price_unit * sol.product_uom_qty) FILTER (WHERE NOT is_discount) AS list_amount,
           SUM(sol.price_subtotal) FILTER (WHERE NOT is_discount) AS product_net,
           SUM(sol.price_subtotal) FILTER (WHERE is_discount) AS discount_net
      FROM (
        SELECT sol.order_id, sol.price_unit, sol.product_uom_qty, sol.price_subtotal,
               (o.discount_product_id IS NOT NULL AND sol.product_id = o.discount_product_id) AS is_discount
          FROM sale_order_line sol
          JOIN orders o ON o.order_id = sol.order_id
         WHERE sol.display_type IS NULL
      ) sol
     GROUP BY sol.order_id
),
returns AS (
    SELECT ro.omni_return_origin_id AS order_id, -SUM(rl.price_subtotal) AS amount
      FROM sale_order ro
      JOIN sale_order_line rl ON rl.order_id = ro.id AND rl.display_type IS NULL
     WHERE ro.omni_is_return AND ro.state = 'sale'
     GROUP BY ro.omni_return_origin_id
),
invoices AS (
    SELECT sol.order_id, MIN(am.invoice_date) AS invoice_date
      FROM sale_order_line sol
      JOIN sale_order_line_invoice_rel rel ON rel.order_line_id = sol.id
      JOIN account_move_line aml ON aml.id = rel.invoice_line_id
      JOIN account_move am ON am.id = aml.move_id
     WHERE am.move_type = 'out_invoice' AND am.state = 'posted'
     GROUP BY sol.order_id
),
escrows AS (
    SELECT e.order_id,
           (ARRAY_AGG(e.id ORDER BY (e.state = 'posted') DESC, e.id DESC))[1] AS escrow_id,
           (ARRAY_AGG(e.state ORDER BY (e.state = 'posted') DESC, e.id DESC))[1] AS escrow_state,
           MAX(e.order_sn) AS order_sn,
           BOOL_OR(e.state = 'posted') AS settled,
           MAX(e.release_time) FILTER (WHERE e.state = 'posted') AS release_time
      FROM omni_shopee_escrow e
     WHERE e.order_id IS NOT NULL
     GROUP BY e.order_id
),
fees AS (
    -- Lines are summed per escrow first, in escrow id order straight from the covering index, so the large table is
    -- never sorted; only the one row per escrow is then summed per order.
    SELECT e.order_id,
           SUM(lf.fee_commission) AS fee_commission, SUM(lf.fee_service) AS fee_service,
           SUM(lf.fee_transaction) AS fee_transaction, SUM(lf.fee_ams) AS fee_ams,
           SUM(lf.fee_shipping) AS fee_shipping, SUM(lf.fee_return_shipping) AS fee_return_shipping,
           SUM(lf.fee_other) AS fee_other, SUM(lf.fee_adjustment) AS fee_adjustment, SUM(lf.total_fees) AS total_fees
      FROM (
        SELECT l.escrow_id,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'commission') AS fee_commission,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'service') AS fee_service,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'transaction') AS fee_transaction,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'ams') AS fee_ams,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'shipping') AS fee_shipping,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'return_shipping') AS fee_return_shipping,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'other') AS fee_other,
               SUM(l.amount) FILTER (WHERE l.fee_type = 'adjustment') AS fee_adjustment,
               SUM(l.amount) AS total_fees
          FROM omni_shopee_escrow_line l
         GROUP BY l.escrow_id
      ) lf
      JOIN omni_shopee_escrow e ON e.id = lf.escrow_id
     WHERE e.state = 'posted' AND e.order_id IS NOT NULL
     GROUP BY e.order_id
),
wallet_entries AS (
    SELECT t.id, t.store_id, t.company_id, t.local_date,
           CASE WHEN wo.omni_is_return THEN wo.omni_return_origin_id ELSE t.order_id END AS order_id,
           CASE WHEN t.transaction_type = %(fsf)s THEN -t.amount ELSE 0 END AS fsf,
           CASE WHEN t.transaction_type = %(fsf)s THEN 0 ELSE t.amount END AS compensation
      FROM omni_shopee_wallet_transaction t
      LEFT JOIN sale_order wo ON wo.id = t.order_id
     WHERE t.transaction_type IN (%(fsf)s, %(adj_center)s, %(return_comp)s)
       AND NOT COALESCE(t.pre_start, FALSE) AND t.state <> 'skipped'
),
wallet AS (
    SELECT order_id, SUM(fsf) AS wallet_fsf, SUM(compensation) AS wallet_compensation
      FROM wallet_entries
     WHERE order_id IS NOT NULL
     GROUP BY order_id
),
cogs AS (
    SELECT CASE WHEN so.omni_is_return THEN so.omni_return_origin_id ELSE so.id END AS order_id,
           -SUM(sm.value) AS net_cogs,
           COUNT(*) FILTER (WHERE sm.value <> 0) AS valued_moves
      FROM stock_move sm
      JOIN sale_order_line sol ON sol.id = sm.sale_line_id
      JOIN sale_order so ON so.id = sol.order_id
     WHERE sm.state = 'done' AND (sm.is_in OR sm.is_out)
     GROUP BY 1
),
base AS (
    SELECT o.order_id, o.company_id, o.store_id, o.date_order, o.omni_payment_type, o.omni_cod_status,
           (o.omni_cod_status = 'failed_loss') AS is_failed_loss,
           (o.date_order AT TIME ZONE 'UTC' AT TIME ZONE o.tz)::date AS order_date,
           iv.invoice_date, es.escrow_id, es.escrow_state, es.order_sn, COALESCE(es.settled, FALSE) AS settled,
           es.release_time,
           COALESCE(l.list_amount, 0) AS list_amount, COALESCE(l.product_net, 0) AS product_net,
           COALESCE(l.discount_net, 0) AS discount_net, COALESCE(r.amount, 0) AS returns,
           COALESCE(c.net_cogs, 0) AS cogs_value, COALESCE(c.valued_moves, 0) = 0 AS missing_cogs,
           COALESCE(f.fee_commission, 0) AS fee_commission, COALESCE(f.fee_service, 0) AS fee_service,
           COALESCE(f.fee_transaction, 0) AS fee_transaction, COALESCE(f.fee_ams, 0) AS fee_ams,
           COALESCE(f.fee_shipping, 0) AS fee_shipping,
           COALESCE(f.fee_return_shipping, 0) AS fee_return_shipping, COALESCE(f.fee_other, 0) AS fee_other,
           COALESCE(f.fee_adjustment, 0) AS fee_adjustment, COALESCE(f.total_fees, 0) AS total_fees,
           COALESCE(w.wallet_fsf, 0) AS wallet_fsf, COALESCE(w.wallet_compensation, 0) AS wallet_compensation
      FROM orders o
      LEFT JOIN lines l ON l.order_id = o.order_id
      LEFT JOIN returns r ON r.order_id = o.order_id
      LEFT JOIN invoices iv ON iv.order_id = o.order_id
      LEFT JOIN escrows es ON es.order_id = o.order_id
      LEFT JOIN fees f ON f.order_id = o.order_id
      LEFT JOIN wallet w ON w.order_id = o.order_id
      LEFT JOIN cogs c ON c.order_id = o.order_id
),
priced AS (
    -- A failed-delivery COD order collected nothing: no revenue, and the goods that did not come back are a loss.
    SELECT b.*,
           CASE WHEN b.is_failed_loss THEN 0 ELSE b.list_amount END AS gross_revenue_v,
           CASE WHEN b.is_failed_loss THEN 0
                ELSE (b.list_amount - b.product_net) - b.discount_net END AS seller_discount_v,
           CASE WHEN b.is_failed_loss THEN 0 ELSE b.returns END AS returns_v,
           CASE WHEN b.is_failed_loss THEN 0 ELSE b.cogs_value END AS net_cogs_v,
           CASE WHEN b.is_failed_loss THEN b.cogs_value ELSE 0 END AS failed_loss_v
      FROM base b
),
rows AS (
    SELECT p.order_id AS id, 'order' AS source, p.company_id, p.store_id, p.order_id, p.escrow_id, p.escrow_state,
           COALESCE(p.order_sn, m.code) AS order_sn,
           p.omni_payment_type, p.omni_cod_status, p.is_failed_loss, p.date_order, p.invoice_date,
           COALESCE(p.invoice_date, p.order_date) AS period_date, p.release_time,
           NOT p.settled AS unsettled_escrow, p.missing_cogs,
           p.gross_revenue_v AS gross_revenue, p.seller_discount_v AS seller_discount, p.returns_v AS returns,
           p.gross_revenue_v - p.seller_discount_v - p.returns_v AS net_revenue,
           p.net_cogs_v AS net_cogs,
           p.gross_revenue_v - p.seller_discount_v - p.returns_v - p.net_cogs_v AS gross_profit,
           p.fee_commission, p.fee_service, p.fee_transaction, p.fee_ams, p.fee_shipping,
           p.fee_return_shipping, p.fee_other, p.fee_adjustment, p.total_fees,
           p.wallet_fsf, p.wallet_compensation, p.failed_loss_v AS failed_loss
      FROM priced p
      LEFT JOIN omni_external_mapping m
             ON m.store_id = p.store_id AND m.res_model = 'sale.order' AND m.res_id = p.order_id
    UNION ALL
    -- Wallet entries that name no sold order (FSF booked before the order was imported, an order that is not a
    -- confirmed sale): kept per transaction so their money still reaches the store's profit.
    SELECT %(offset)s + we.id, 'wallet', we.company_id, we.store_id, NULL::integer, NULL::integer, NULL::varchar,
           NULL::varchar, NULL::varchar, NULL::varchar, FALSE, NULL::timestamp, NULL::date, we.local_date,
           NULL::timestamp, FALSE, FALSE,
           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, we.fsf, we.compensation, 0
      FROM wallet_entries we
      LEFT JOIN orders o ON o.order_id = we.order_id
     WHERE o.order_id IS NULL
)
SELECT r.*,
       r.gross_profit - r.total_fees - r.wallet_fsf + r.wallet_compensation - r.failed_loss AS net_profit,
       CASE WHEN r.net_revenue = 0 THEN 0
            ELSE (r.gross_profit - r.total_fees - r.wallet_fsf + r.wallet_compensation - r.failed_loss)
                 / r.net_revenue END AS net_margin,
       co.currency_id
  FROM rows r
  JOIN res_company co ON co.id = r.company_id
"""

# (index name, table, columns): only what EXPLAIN ANALYZE showed the query using on 50,000 orders. The fee index
# covers the per-escrow sums (index-only scan in escrow order, no sort); the wallet index serves the order join.
INDEXES = (
    ('omni_shopee_report_fee_idx', 'omni_shopee_escrow_line', ('escrow_id', 'fee_type', 'amount')),
    ('omni_shopee_report_wallet_idx', 'omni_shopee_wallet_transaction', ('order_id',)),
)
# Valued stock moves of the sale lines: the only rows the cogs CTE reads. Partial, so the index stays small.
PARTIAL_INDEXES = (
    ('omni_shopee_report_move_idx', 'stock_move', ('sale_line_id',),
     "state = 'done' AND sale_line_id IS NOT NULL"),
)


class OmniShopeePnlReport(models.Model):
    """Profit and loss, in company currency and without VAT, one row per sold order of a Shopee store."""

    _name = 'omni.shopee.pnl.report'
    _description = 'Shopee Profit and Loss'
    _auto = False
    _order = 'period_date desc, id'
    _rec_name = 'order_sn'

    source = fields.Selection(
        [('order', 'Order'), ('wallet', 'Wallet Entry without Order')], readonly=True,
        help='A wallet entry that names no sold order still counts in the profit of its store.')
    company_id = fields.Many2one('res.company', readonly=True)
    currency_id = fields.Many2one('res.currency', readonly=True)
    store_id = fields.Many2one('omni.store', readonly=True)
    order_id = fields.Many2one('sale.order', readonly=True)
    escrow_id = fields.Many2one('omni.shopee.escrow', readonly=True)
    order_sn = fields.Char(string='Order SN', readonly=True)
    omni_payment_type = fields.Selection(OMNI_PAYMENT_TYPES, string='Payment Type', readonly=True)
    omni_cod_status = fields.Selection(COD_STATUSES, string='COD Status', readonly=True)
    escrow_state = fields.Selection(ESCROW_STATES, readonly=True)
    is_failed_loss = fields.Boolean(string='COD Failed Delivery', readonly=True)
    unsettled_escrow = fields.Boolean(
        string='Escrow Not Settled', readonly=True, help='No settled escrow yet: the marketplace fees are not known.')
    missing_cogs = fields.Boolean(
        string='Missing COGS', readonly=True,
        help='No valued stock move for this order: its cost of goods is shown as zero, not as a real cost.')
    date_order = fields.Datetime(string='Order Date', readonly=True)
    invoice_date = fields.Date(readonly=True)
    period_date = fields.Date(
        string='Period', readonly=True,
        help='The invoice date; the order date (shop time zone) while the order has no posted invoice.')
    release_time = fields.Datetime(string='Escrow Release', readonly=True)

    gross_revenue = fields.Monetary(readonly=True, help='List price of the goods, before any discount.')
    seller_discount = fields.Monetary(
        string='Seller Discounts', readonly=True, help='Product discounts and the vouchers funded by the shop.')
    returns = fields.Monetary(readonly=True, help='Return orders of this order, once.')
    net_revenue = fields.Monetary(readonly=True)
    net_cogs = fields.Monetary(
        string='Net COGS', readonly=True,
        help='Cost of the goods delivered minus the cost of the goods taken back, from the stock valuation of Odoo.')
    gross_profit = fields.Monetary(readonly=True)
    fee_commission = fields.Monetary(string='Commission', readonly=True)
    fee_service = fields.Monetary(string='Service Fee', readonly=True)
    fee_transaction = fields.Monetary(string='Transaction Fee', readonly=True)
    fee_ams = fields.Monetary(string='Affiliate Fee', readonly=True)
    fee_shipping = fields.Monetary(string='Seller Shipping Fee', readonly=True)
    fee_return_shipping = fields.Monetary(string='Return Shipping Fee', readonly=True)
    fee_other = fields.Monetary(string='Other Fees', readonly=True)
    fee_adjustment = fields.Monetary(string='Shopee Adjustments', readonly=True)
    total_fees = fields.Monetary(readonly=True)
    wallet_fsf = fields.Monetary(string='Failed Delivery Fee (FSF)', readonly=True)
    wallet_compensation = fields.Monetary(
        string='Compensation and Adjustments', readonly=True,
        help='Positive adjustments and return compensation paid by Shopee to the wallet.')
    failed_loss = fields.Monetary(
        string='Failed Delivery Loss', readonly=True,
        help='Cost of the goods of a failed COD delivery that did not come back to stock. Kept apart from Net COGS.')
    net_profit = fields.Monetary(readonly=True)
    # A ratio cannot be added up: no aggregation in pivot and graph. The margin of a group is its net profit over
    # its net revenue, a fraction shown as a percentage.
    net_margin = fields.Float(readonly=True, aggregator=None)

    def init(self):
        drop_view_if_exists(self.env.cr, self._table)
        for name, table, columns in INDEXES:
            create_index(self.env.cr, name, table, list(columns))
        for name, table, columns, where in PARTIAL_INDEXES:
            create_index(self.env.cr, name, table, list(columns), where=where)
        self.env.cr.execute(SQL(
            'CREATE VIEW %s AS (%s)', SQL.identifier(self._table),
            SQL(REPORT_QUERY, fsf=T_FSF, adj_center=T_ADJ_CENTER, return_comp=T_RETURN_COMP,
                offset=WALLET_ROW_OFFSET)))

    def _open(self, model, record):
        self.ensure_one()
        if not record:
            raise UserError(self.env._('There is no such record for this row.'))
        return {'type': 'ir.actions.act_window', 'res_model': model, 'res_id': record.id, 'view_mode': 'form'}

    def action_open_order(self):
        """Drill down to the sale order of the row."""
        return self._open('sale.order', self.order_id)

    def action_open_escrow(self):
        """Drill down to the escrow of the row."""
        return self._open('omni.shopee.escrow', self.escrow_id)

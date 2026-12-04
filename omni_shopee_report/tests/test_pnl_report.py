# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,invalid-name,import-error,no-name-in-module,missing-function-docstring
"""Profit and loss report: AC-FIN-01 (revenue and fees), AC-FIN-02 (returns), AC-FIN-03 (COGS), access, volume."""
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.fields import Command

from odoo.addons.omni_shopee_payment.tests.escrow_fixtures import ESCROW_FIXTURES
from odoo.addons.omni_shopee_wallet.const import T_ADJ_CENTER, T_ESCROW_ADD, T_FSF, T_RETURN_COMP, T_WD_COMPLETED

from .common import PnlCase

# the two escrow fixtures the payment module ships; read by position, not retyped
SETTLED_SN, OTHER_SN = list(ESCROW_FIXTURES)[:2]


@tagged('post_install', '-at_install')
class TestPnlRevenueAndFees(PnlCase):
    """AC-FIN-01: revenue without VAT and the fees of the settled escrow, once."""

    def test_settled_order_profit(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        amount = self.invoice_amount(SETTLED_SN)
        self.assertEqual(row.gross_revenue, amount)
        self.assertEqual(row.net_revenue, amount)
        self.assertEqual(row.total_fees, escrow.fee_total)
        self.assertGreater(row.total_fees, 0)
        self.assertEqual(row.net_profit, row.net_revenue - row.total_fees)
        self.assertFalse(row.unsettled_escrow)
        self.assertEqual(row.escrow_id, escrow)
        self.assertEqual(row.order_sn, SETTLED_SN)
        self.assertEqual(row.store_id, self.shopee_store)
        self.assertEqual(row.period_date, order.invoice_ids.invoice_date)
        self.assertEqual(row.release_time, escrow.release_time)

    def test_fee_columns_add_up(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        columns = ('fee_commission', 'fee_service', 'fee_transaction', 'fee_ams', 'fee_shipping',
                   'fee_return_shipping', 'fee_other', 'fee_adjustment')
        self.assertEqual(sum(row[column] for column in columns), row.total_fees)

    def test_order_without_settled_escrow_has_no_fees(self):
        order = self.make_order('NOESCROW1', 550000)
        self.invoice(order)
        row = self.row(order)
        self.assertTrue(row.unsettled_escrow)
        self.assertEqual(row.total_fees, 0)
        self.assertEqual(row.net_profit, 550000)

    def test_two_settled_orders_two_rows(self):
        first, _escrow = self.settle_escrow(SETTLED_SN)
        second, _escrow = self.settle_escrow(OTHER_SN)
        self.env.flush_all()
        rows = self.Report.search([('order_id', 'in', (first | second).ids)])
        self.assertEqual(len(rows), 2)
        total = self.Report._read_group([('order_id', 'in', (first | second).ids)], [], ['net_profit:sum'])
        self.assertEqual(total[0][0], sum(rows.mapped('net_profit')))

    def test_default_period_is_invoice_date_and_release_filter_stays(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        self.assertEqual(row.period_date, order.invoice_ids.invoice_date)
        found = self.Report.search([('release_time', '=', escrow.release_time), ('order_id', '=', order.id)])
        self.assertEqual(found, row)

    def test_period_falls_back_to_order_date_without_invoice(self):
        order = self.make_order('NOINVOICE1', 110000)
        row = self.row(order)
        self.assertFalse(row.invoice_date)
        self.assertTrue(row.period_date)


@tagged('post_install', '-at_install')
class TestPnlCogs(PnlCase):
    """AC-FIN-03: COGS from the stock valuation of Odoo, never from the Shopee escrow."""

    def test_net_cogs_from_stock_valuation(self):
        order = self.stock_order('COGS1', qty=2, price=110000, cost=63000)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 126000)
        self.assertFalse(row.missing_cogs)
        self.assertEqual(row.gross_profit, 220000 - 126000)

    def test_missing_cogs_is_flagged_not_invented(self):
        order = self.stock_order('COGS2', deliver=False)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 0)
        self.assertTrue(row.missing_cogs)

    def test_shopee_cost_of_goods_sold_is_never_the_cogs(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        self.assertTrue(escrow.cost_of_goods_sold, 'the escrow carries Shopee\'s goods value')
        row = self.row(order)
        self.assertEqual(row.net_cogs, 0)
        self.assertTrue(row.missing_cogs)

    def test_return_nets_revenue_and_cogs(self):
        order = self.stock_order('COGS3', qty=2, price=110000, cost=63000)
        self.invoice(order)
        ret = self.make_return(order, 'RET-COGS3', status='REFUND_PAID', confirm=True)
        for picking in ret.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel')):
            self.validate_picking(picking)
        row = self.row(order)
        self.assertEqual(row.returns, 220000)
        self.assertEqual(row.net_revenue, 0)
        self.assertEqual(row.net_cogs, 0, 'the goods came back to stock')
        self.assertEqual(self.Report.search_count([('order_id', '=', ret.id)]), 0, 'a return is not a sale')

    def test_partial_return_cogs_is_outgoing_minus_incoming_and_positive(self):
        """stock_move.value is negative going out and positive coming in: Net COGS is the cost still sold."""
        order = self.stock_order('COGS5', qty=3, price=110000, cost=63000)
        out_moves = order.order_line.move_ids.filtered(lambda m: m.is_out)
        self.assertEqual(sum(out_moves.mapped('value')), -3 * 63000, 'the delivery is stored negative')
        self.assertEqual(self.row(order).net_cogs, 3 * 63000)
        ret = self.partial_return(order, 1)
        in_moves = ret.order_line.move_ids.filtered(lambda m: m.is_in)
        self.assertEqual(sum(in_moves.mapped('value')), 63000, 'the receipt is stored positive')
        row = self.row(order)
        self.assertEqual(row.net_cogs, 2 * 63000, 'delivered value minus returned value')
        self.assertGreater(row.net_cogs, 0)
        self.assertFalse(row.missing_cogs)

    def test_failed_cod_loss_is_a_separate_line(self):
        order = self.stock_order('COGS4', qty=1, price=110000, cost=63000)
        order._omni_cod_status_internal().write({'omni_cod_status': 'failed_loss'})
        row = self.row(order)
        self.assertEqual(row.gross_revenue, 0)
        self.assertEqual(row.net_revenue, 0)
        self.assertEqual(row.net_cogs, 0)
        self.assertEqual(row.failed_loss, 63000)
        self.assertEqual(row.net_profit, -63000)


@tagged('post_install', '-at_install')
class TestPnlWallet(PnlCase):
    """AC-FIN-02: wallet money enters once, and the lines that duplicate the escrow stay out."""

    def test_fsf_and_compensation_reach_the_order(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        before = self.row(order).net_profit
        for ttype, amount in ((T_FSF, -7300), (T_ADJ_CENTER, 3300), (T_RETURN_COMP, 2000)):
            tx = self.make_tx(ttype, amount, order_sn=SETTLED_SN)
            tx._process_one()
            self.assertEqual(tx.order_id, order)
        row = self.row(order)
        self.assertEqual(row.wallet_fsf, 7300)
        self.assertEqual(row.wallet_compensation, 5300)
        self.assertEqual(row.net_profit, before - 7300 + 5300)

    def test_escrow_verified_and_withdrawals_are_ignored(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        before = self.row(order).net_profit
        self.make_tx(T_ESCROW_ADD, 281357, order_sn=SETTLED_SN).order_id = order
        self.make_tx(T_WD_COMPLETED, -110000, order_sn=SETTLED_SN).order_id = order
        row = self.row(order)
        self.assertEqual((row.wallet_fsf, row.wallet_compensation), (0, 0))
        self.assertEqual(row.net_profit, before)

    def test_rows_before_the_opening_date_are_ignored(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.make_tx(T_FSF, -7300, order_sn=SETTLED_SN, pre_start=True).order_id = order
        self.assertEqual(self.row(order).wallet_fsf, 0)

    def test_wallet_entry_without_order_still_counts_for_the_store(self):
        tx = self.make_tx(T_FSF, -4300, order_sn='UNKNOWN-ORDER')
        tx._process_one()
        self.assertFalse(tx.order_id)
        self.env.flush_all()
        rows = self.Report.search([('source', '=', 'wallet'), ('store_id', '=', self.shopee_store.id)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.wallet_fsf, 4300)
        self.assertEqual(rows.net_profit, -4300)
        self.assertFalse(rows.order_id)
        with self.assertRaises(Exception):
            rows.action_open_order()


@tagged('post_install', '-at_install')
class TestPnlAccess(PnlCase):
    """Read-only access, limited to the companies of the user."""

    def test_accounting_manager_reads_and_cannot_write(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.env.flush_all()
        rows = self.Report.with_user(self.manager).search([('order_id', '=', order.id)])
        self.assertEqual(len(rows), 1)
        with self.assertRaises(AccessError):
            rows.with_user(self.manager).write({'order_sn': 'X'})
        with self.assertRaises(AccessError):
            self.Report.with_user(self.manager).create({'order_sn': 'X'})
        with self.assertRaises(AccessError):
            rows.with_user(self.manager).unlink()

    def test_report_group_implied_by_accounting_manager(self):
        group = self.env.ref('omni_shopee_report.group_omni_report_user')
        self.assertIn(group, self.manager.all_group_ids)
        self.assertNotIn(group, self.accountant.all_group_ids)

    def test_user_without_the_group_is_refused(self):
        with self.assertRaises(AccessError):
            self.Report.with_user(self.billing).search([])

    def test_other_company_user_sees_nothing(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.env.flush_all()
        self.assertEqual(self.Report.with_user(self.acc_manager_b).search_count([('order_id', '=', order.id)]), 0)

    def test_report_user_reads_store_name_without_store_access(self):
        """The group gives the report only: the store name still shows (many2one names are read without the
        comodel right), and the person gains no access to the stores themselves."""
        order, _escrow = self.settle_escrow(SETTLED_SN)
        user = new_test_user(
            self.env, login='pnl_reader', groups='omni_shopee_report.group_omni_report_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        self.env.flush_all()
        result = self.Report.with_user(user).web_search_read(
            [('order_id', '=', order.id)], {'store_id': {'fields': {'display_name': {}}}, 'order_sn': {}})
        self.assertEqual(result['records'][0]['store_id']['display_name'], self.shopee_store.display_name)
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(user).read(['name'])

    def test_accounting_manager_gains_no_store_access(self):
        """account.group_account_manager implies the report group, which must not open the Omnichannel stores."""
        self.assertNotIn(self.env.ref('omni_core.group_omni_user'), self.manager.all_group_ids)
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.manager).read(['name'])


@tagged('post_install', '-at_install')
class TestPnlViews(PnlCase):
    """The shipped views load and the drill-down opens the source records."""

    def test_drill_down(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        self.assertEqual(row.action_open_order()['res_id'], order.id)
        self.assertEqual(row.action_open_escrow()['res_id'], escrow.id)

    def test_views_and_search_by_store(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.env.flush_all()
        report = self.Report.with_user(self.manager)
        for view_type in ('list', 'form', 'pivot', 'graph', 'search'):
            self.assertTrue(report.get_view(view_type=view_type)['arch'])
        groups = report._read_group([('order_id', '=', order.id)], ['store_id'], ['net_profit:sum'])
        self.assertEqual(groups[0][0], self.shopee_store)

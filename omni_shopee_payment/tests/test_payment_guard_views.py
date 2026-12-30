# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from unittest.mock import patch

from lxml import etree

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import new_test_user

from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient  # pylint: disable=import-error,no-name-in-module

# Odoo resolves cross-addon imports from addons_path at runtime.
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee.tests.ui_view_common import view_arch_and_specification

from .common import ShopeePaymentCase


class TestPaymentGuardViews(ShopeePaymentCase):
    """Source view guards and the intersection of accounting and Omni permissions."""

    @classmethod
    def setUpClass(cls):
        """Use the three real profiles; sale access only permits opening sale forms."""
        super().setUpClass()
        cls.operator = new_test_user(
            cls.env, login='sp_fetch_operator',
            groups='omni_core.group_omni_user,account.group_account_user,sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.omni_only = new_test_user(
            cls.env, login='sp_fetch_omni', groups='omni_core.group_omni_user,sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])

    def test_fetch_button_never_releases(self):
        order = self.make_order('SYN-ORDER-16', self.invoice_amount('SYN-ORDER-16'))
        self.invoice(order)
        with self.mock_shopee('SYN-ORDER-16'):  # escrow detail + order detail (currency)
            order.with_user(self.operator).action_shopee_fetch_escrow()
        escrow = self.escrow('SYN-ORDER-16')
        self.assertEqual(escrow.state, 'pending')
        self.assertEqual(order.action_view_shopee_escrow()['res_model'], 'omni.shopee.escrow')

    def test_views_load(self):
        for xmlid in ('omni_shopee_payment.view_shopee_escrow_form',
                      'omni_shopee_payment.view_shopee_escrow_list',
                      'omni_shopee_payment.view_shopee_escrow_search',
                      'omni_shopee_payment.view_omni_store_form_shopee_payment',
                      'omni_shopee_payment.view_order_form_shopee_escrow',
                      'omni_shopee_payment.view_shopee_escrow_reason_wizard_form',
                      'omni_shopee_payment.view_shopee_escrow_recover_wizard_form'):
            view = self.env.ref(xmlid)
            self.env[view.model].get_view(view.id)
        view = self.env.ref('omni_shopee_payment.view_shopee_escrow_list')
        arch = self.env[view.model].with_user(self.accountant).get_view(view.id, 'list')['arch']
        list_root = etree.fromstring(arch)
        self.assertEqual(list_root.get('delete'), '0')
        columns = list_root.xpath('/list/field[@optional="show"]/@name')
        self.assertIn('store_id', columns)
        self.assertIn('review_reason', columns)
        form_arch = self.env['omni.shopee.escrow'].with_user(self.accountant).get_view(view_type='form')['arch']
        form_root = etree.fromstring(form_arch)
        self.assertEqual(form_root.get('delete'), '0')
        order_sn = form_root.xpath("//div[contains(@class, 'oe_title')]//field[@name='order_sn']")
        self.assertEqual(len(order_sn), 1)
        self.assertEqual(order_sn[0].get('widget'), 'CopyClipboardChar')

    def test_accountant_reads_escrow_views(self):
        """Load escrow list and form data without any Omnichannel role."""
        sn = 'SYN-ORDER-16'
        order = self.make_order(sn, self.invoice_amount(sn))
        self.invoice(order)
        escrow = self.sync(sn, released=False)
        self.assertEqual(len(escrow.exists()), 1)
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        fee_lines = escrow.line_ids.read(['fee_type', 'label', 'amount'])
        self.assertEqual(len(fee_lines), 3, 'The escrow fixture must contain all three fee lines')
        history = self.env['omni.shopee.escrow.settlement'].create({
            'escrow_id': escrow.id,
            'settlement_type': 'payment',
            'posted_by': self.accountant.id,
        })
        record = escrow.with_user(self.accountant)

        for view_type in ('list', 'form'):
            with self.subTest(view_type=view_type):
                view = self.env.ref(f'omni_shopee_payment.view_shopee_escrow_{view_type}')
                arch, spec = view_arch_and_specification(record, view.id, view_type)
                for required in ('order_sn', 'store_id', 'state', 'fee_total'):
                    self.assertIn(required, spec, f'Escrow {view_type} is missing {required}')
                if view_type == 'form':
                    for page, field in (('fees', 'line_ids'), ('history', 'settlement_log_ids')):
                        self.assertIsNotNone(
                            arch.find(f".//page[@name='{page}']/field[@name='{field}']"),
                            f'Escrow form is missing {page}/{field} for the accountant',
                        )

                self.env.flush_all()
                self.env.invalidate_all()
                if view_type == 'list':
                    rows = record.web_search_read([('id', '=', record.id)], spec)['records']
                else:
                    rows = record.web_read(spec)
                self.assertEqual([row['id'] for row in rows], record.ids)
                self.assertEqual(rows[0]['order_sn'], sn)
                if view_type == 'form':
                    self._assert_accountant_reads_escrow_details(rows[0], fee_lines, history.id)

    def _assert_accountant_reads_escrow_details(self, row, fee_lines, history_id):
        columns = ('id', 'fee_type', 'label', 'amount')
        self.assertCountEqual(
            [tuple(line[column] for column in columns) for line in row['line_ids']],
            [tuple(line[column] for column in columns) for line in fee_lines],
            'The accountant must be able to read every fee line and its displayed values',
        )
        self.assertEqual([entry['id'] for entry in row['settlement_log_ids']], [history_id])
        entry = row['settlement_log_ids'][0]
        self.assertEqual(entry['settlement_type'], 'payment')
        self.assertEqual(entry['posted_by']['id'], self.accountant.id)

    def test_payment_only_from_escrow(self):
        """All configured invoice steps leave payment creation to the released escrow."""
        sn = 'SYN-ORDER-16'
        order = self.make_order(sn, self.invoice_amount(sn))
        before = self.env['account.payment'].search([])
        states = self.env['omni.order.state'].create([
            {'store_id': self.shopee_store.id, 'code': code, 'name': code}
            for code in ('S2_INVOICE_DRAFT', 'S2_INVOICE_POSTED')])
        for state in states:
            state.write({'create_invoice': True, 'validate_invoice': state.code == 'S2_INVOICE_POSTED',
                         'invoice_journal_id': self.sale_journal.id})
            self.assertTrue(order._omni_set_status(state.code), order.omni_state_error)
            self.assertEqual(self.env['account.payment'].search([]), before)
            self.assertEqual(order.invoice_ids.state,
                             'posted' if state.code == 'S2_INVOICE_POSTED' else 'draft')
        self.assertTrue(states)
        self.assertTrue(order.invoice_ids)
        self.assertTrue(all(move.state == 'posted' for move in order.invoice_ids))
        escrow = self.sync(sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(self.env['account.payment'].search([]) - before, escrow.payment_id)

    def test_fetch_three_profiles(self):
        """Only the intersection exposes the button and can refresh an escrow."""
        sn = 'SYN-ORDER-16'
        order = self.make_order(sn, self.invoice_amount(sn))
        self.invoice(order)
        escrow = self.sync(sn, released=False)
        before = escrow.read(['state', 'release_time', 'raw_data', 'payment_id'])
        view = self.env.ref('sale.view_order_form')
        for user, allowed in ((self.accountant, False), (self.omni_only, False), (self.operator, True)):
            with self.subTest(user=user.login):
                arch = self.env['sale.order'].with_user(user).get_view(view.id, 'form')['arch']
                # lxml is a C extension without a Python member stub.
                # pylint: disable=c-extension-no-member
                buttons = etree.fromstring(arch.encode()).xpath("//button[@name='action_shopee_fetch_escrow']")
                self.assertEqual(bool(buttons), allowed)
                detail = self.fixture(sn)
                if allowed:
                    detail['order_income']['escrow_amount'] += 1
                with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=detail) as api:
                    if allowed:
                        self.assertTrue(order.with_user(user).action_shopee_fetch_escrow())
                        api.assert_called_once_with(sn)
                        self.assertEqual(escrow.raw_data, detail)
                    else:
                        with self.assertRaises(AccessError):
                            order.with_user(user).action_shopee_fetch_escrow()
                        api.assert_not_called()
                        self.assertEqual(escrow.read(['state', 'release_time', 'raw_data', 'payment_id']), before)
        self.assertFalse(escrow.release_time)
        self.assertFalse(escrow.payment_id)

    def test_fetch_checks_store_read_before_api(self):
        """Even both groups cannot fetch a store excluded by its company rule."""
        sn = 'SYN-ORDER-16'
        order = self.make_order(sn, self.invoice_amount(sn))
        with patch.object(type(self.env['omni.store']), 'check_access', side_effect=AccessError('store denied')):
            with patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as api:
                with self.assertRaises(AccessError):
                    order.with_user(self.operator).action_shopee_fetch_escrow()
                api.assert_not_called()
        self.assertFalse(self.escrow(sn))

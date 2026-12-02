# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring,invalid-name
# pylint: disable=c-extension-no-member,expression-not-assigned,import-error,no-name-in-module
"""Overview kanban: the count of fee invoices still in draft."""
from lxml import etree

from odoo.exceptions import AccessError

from .common import ShopeeInvoiceCase


class TestInvoiceStoreOverview(ShopeeInvoiceCase):

    def test_counts_only_draft_fee_invoices_of_the_store(self):
        invoice = self.make_invoice(itemised=False)
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(self.shopee_store.with_user(self.accountant).draft_fee_invoice_count, 1)
        self.assertEqual(self.foreign_store.with_user(self.accountant).draft_fee_invoice_count, 0)

    def test_action_opens_the_draft_fee_invoices_of_the_store(self):
        invoice = self.make_invoice(itemised=False)
        action = self.shopee_store.action_omni_open_draft_fee_invoices()
        self.assertEqual(self.env['omni.shopee.fee.invoice'].search(action['domain']), invoice)

    def test_counter_is_hidden_from_a_user_without_accounting_rights(self):
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).draft_fee_invoice_count  # pylint: disable=pointless-statement

    def _pages(self, user):
        arch = etree.fromstring(self.env['omni.store'].with_user(user).get_view(view_type='form')['arch'])
        return arch, [page.get('name') for page in arch.xpath('//notebook/page')]

    def test_tab_comes_after_the_payments_tab_for_a_manager_only(self):
        _arch, pages = self._pages(self.manager_a)
        self.assertGreater(pages.index('shopee_invoice'), pages.index('shopee_payment'))
        _arch, pages = self._pages(self.user_a)
        self.assertNotIn('shopee_invoice', pages)

    def test_tab_stays_within_its_field_budget(self):
        arch, _pages = self._pages(self.manager_a)
        count = len(arch.xpath("//notebook/page[@name='shopee_invoice']//field[not(ancestor::list)]"))
        self.assertLessEqual(count, 15)

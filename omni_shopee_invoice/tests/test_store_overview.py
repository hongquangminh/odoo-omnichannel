# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring
"""Overview kanban: the count of fee invoices still in draft."""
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

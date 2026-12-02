# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,duplicate-code
# pylint: disable=c-extension-no-member
"""Vietnamese acceptance: a real business error, a configuration field label, a menu and an alert summary."""
from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import tagged

from ..const import ALERT_BREAK, T_FSF
from .common import WalletSyncCase

VI = 'vi_VN'


@tagged('post_install', '-at_install', 'omni_i18n')
class TestVietnamese(WalletSyncCase):
    """Load the shipped catalog and exercise the user's Vietnamese context."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['res.lang']._activate_lang(VI)
        cls.env['ir.module.module']._load_module_terms(['omni_shopee_wallet'], [VI], overwrite=True)
        cls.env = cls.env(context=dict(cls.env.context, lang=VI))

    def test_a_business_error_is_vietnamese(self):
        tx = self.make_tx(T_FSF, -1)                       # a new transaction cannot be booked to suspense
        self.assertEqual(tx.state, 'new')
        with self.assertRaises(UserError) as caught:
            tx.with_user(self.accountant).with_context(lang=VI).action_book_suspense()
        self.assertEqual(str(caught.exception), f'Giao dịch {tx.transaction_id} hiện không thể ghi vào TK chờ xử lý.')

    def test_a_configuration_field_label_is_vietnamese(self):
        fields = self.env['omni.store'].fields_get(['shopee_wallet_suspense_account_id', 'shopee_wallet_sync_enabled'])
        self.assertEqual(fields['shopee_wallet_suspense_account_id']['string'], 'TK chờ xử lý ví')
        self.assertEqual(fields['shopee_wallet_sync_enabled']['string'], 'Đồng bộ ví Shopee')

    def test_a_wallet_menu_is_vietnamese(self):
        self.assertEqual(self.env.ref('omni_shopee_wallet.menu_omni_shopee_wallet_transaction').name, 'Giao dịch ví')
        self.assertEqual(self.env.ref('omni_shopee_wallet.menu_omni_shopee_wallet_balance_check').name,
                         'Kiểm tra số dư ví')
        self.assertEqual(self.env.ref('omni_shopee_wallet.menu_omni_shopee_wallet_sync_state').name, 'Đồng bộ ví')

    def test_an_alert_summary_is_vietnamese(self):
        """The third consecutive chain break raises the real alert on the sync state, in the user's language."""
        self.set_alert_user()
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5)])
        items[1]['current_balance'] += 3
        store = self.shopee_store.with_context(lang=VI)
        with self.serve(items):
            for _run in range(3):
                store._shopee_wallet_sync()
        activities = self.alerts(ALERT_BREAK)
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.summary, 'Đứt chuỗi số dư ví Shopee')
        self.assertIn('số dư ví Shopee', str(activities.note))

    def _manager_form_pages(self):
        manager = self.env["res.users"].create({
            "name": "I18N Overview Manager", "login": "i18n_overview_manager",
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id, self.env.ref("omni_core.group_omni_manager").id])],
        })
        arch = self.env["omni.store"].with_user(manager).get_view(view_type="form")["arch"]
        return {page.get("name"): page.get("string") for page in etree.fromstring(arch).xpath("//notebook/page")}

    def test_vietnamese_wallet_tab_and_counter(self):
        self.assertEqual(self._manager_form_pages()["shopee_wallet"], "Shopee – Ví Shopee")
        self.assertEqual(self.env["omni.store"].fields_get(["wallet_review_count"])["wallet_review_count"]["string"],
                         "Ví cần xem xét")

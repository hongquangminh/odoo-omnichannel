# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install", "omni_i18n")
class TestVietnamese(TransactionCase):
    """Load the shipped catalog and exercise the user's Vietnamese context."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("vi_VN")
        cls.env["ir.module.module"]._load_module_terms(["omni_shopee_payment"], ["vi_VN"], overwrite=True)
        cls.env = cls.env(context=dict(cls.env.context, lang="vi_VN"))

    def test_vietnamese_escrow_error(self):
        with self.assertRaises(UserError) as caught:
            self.env["omni.shopee.escrow"].action_mark_manual("")
        self.assertEqual(str(caught.exception), "Cần nhập lý do.")

    def test_vietnamese_field_and_menu(self):
        label = self.env["omni.store"].fields_get(["shopee_wallet_journal_id"])["shopee_wallet_journal_id"]["string"]
        self.assertEqual(label, "Journal ví Shopee")
        self.assertEqual(self.env.ref("omni_shopee_payment.menu_shopee_escrow_accounting").name, "Đối soát escrow")

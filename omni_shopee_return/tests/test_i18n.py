# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install", "omni_i18n")
class TestVietnamese(TransactionCase):
    """Load the shipped catalog and exercise the user's Vietnamese context."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("vi_VN")
        cls.env["ir.module.module"]._load_module_terms(["omni_shopee_return"], ["vi_VN"], overwrite=True)
        cls.env = cls.env(context=dict(cls.env.context, lang="vi_VN"))

    def test_vietnamese_return_validation(self):
        with self.assertRaises(ValidationError) as caught:
            self.env["sale.order"].create({"omni_is_return": True})
        self.assertEqual(str(caught.exception), "Đơn hoàn phải có đơn gốc.")

    def test_vietnamese_field_and_menu(self):
        label = self.env["omni.shopee.order.skipped.return"].fields_get(["return_sn"])["return_sn"]["string"]
        self.assertEqual(label, "Mã yêu cầu hoàn")
        self.assertEqual(self.env.ref("omni_shopee_return.menu_shopee_order_skipped_return_accounting").name,
                         "Yêu cầu hoàn chờ đơn gốc")

    def test_refund_warning_is_not_duplicated_across_languages(self):
        store = self.env["omni.store"].create({"name": "I18N Return Store", "channel": "shopee"})
        order = self.env["sale.order"].create({"partner_id": self.env.user.partner_id.id})
        for lang in ("vi_VN", "en_US", "vi_VN"):
            store.with_context(lang=lang)._shopee_check_refund_amount_mismatch(order, 123)
        warnings = order.message_ids.filtered(lambda message: "123" in str(message.body))
        self.assertEqual(len(warnings), 1)
        self.assertIn("CẢNH BÁO LỆCH TIỀN HOÀN", str(warnings.body))

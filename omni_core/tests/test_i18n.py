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
        cls.env["ir.module.module"]._load_module_terms(["omni_core"], ["vi_VN"], overwrite=True)
        cls.env = cls.env(context=dict(cls.env.context, lang="vi_VN"))

    def test_vietnamese_import_error(self):
        store = self.env["omni.store"].create({"name": "I18N Store", "channel": "none"})
        with self.assertRaises(UserError) as caught:
            store.action_omni_import_orders_now()
        self.assertEqual(str(caught.exception), 'Chức năng nhập đơn chưa được bật cho cửa hàng "I18N Store".')

    def test_vietnamese_field_and_menu(self):
        self.assertEqual(self.env["omni.store"].fields_get(["channel"])["channel"]["string"], "Kênh")
        self.assertEqual(self.env.ref("omni_core.menu_omni_store").name, "Cửa hàng")

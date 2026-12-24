# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring,duplicate-code
# pylint: disable=c-extension-no-member
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_open
from odoo.tools.translate import code_translations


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
        store._omni_link_cron(self.env["ir.cron"])
        with self.assertRaises(UserError) as caught:
            store.action_omni_import_orders_now()
        self.assertEqual(
            str(caught.exception),
            'Cửa hàng "I18N Store": hãy cấu hình người dùng đồng bộ cho tác vụ nhập đơn theo lịch.',
        )
        fields = self.env["omni.import.run"].fields_get(["triggered_by_id"])
        self.assertEqual(fields["triggered_by_id"]["string"], "Người kích hoạt")

    def test_vietnamese_default_product_activity(self):
        self.env.company.account_sale_tax_id = False
        store = self.env["omni.store"].create({"name": "I18N Default Products"})
        activity = store.activity_ids.filtered(lambda act: act.omni_alert_key == "omni_default_products_created")
        self.assertEqual(activity.summary, "Rà soát thuế và tài khoản doanh thu của sản phẩm mặc định")
        self.assertIn("chưa gán thuế bán", activity.note)

    def test_vietnamese_field_and_menu(self):
        self.assertEqual(self.env["omni.store"].fields_get(["channel"])["channel"]["string"], "Kênh")
        self.assertEqual(self.env.ref("omni_core.menu_omni_store").name, "Cửa hàng")
        self.assertEqual(self.env.ref("omni_core.menu_omni_channel_account").name, "Tài khoản kênh")

    def _manager_form_pages(self):
        manager = self.env["res.users"].create({
            "name": "I18N Overview Manager", "login": "i18n_overview_manager",
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id, self.env.ref("omni_core.group_omni_manager").id])],
        })
        arch = self.env["omni.store"].with_user(manager).get_view(view_type="form")["arch"]
        return {page.get("name"): page.get("string") for page in etree.fromstring(arch).xpath("//notebook/page")}

    def test_vietnamese_overview_menus_and_tabs(self):
        self.assertEqual(self.env.ref("omni_core.menu_omni_overview").name, "Tổng quan")
        self.assertEqual(self.env.ref("omni_core.menu_omni_exceptions").name, "Ngoại lệ")
        self.assertEqual(self.env.ref("omni_core.menu_omni_finance").name, "Tài chính")
        self.assertEqual(self.env.ref("omni_core.menu_omni_technical").name, "Kỹ thuật")
        pages = self._manager_form_pages()
        self.assertEqual(pages["products"], "Sản phẩm & Mặc định")
        self.assertEqual(pages["checkpoints"], "Đồng bộ & Cảnh báo")

    def test_vietnamese_dashboard_tooltip_single_percent(self):
        with file_open("omni_core/static/src/dashboard/sales_dashboard.js") as handle:
            js_source = handle.read()
        msgid = "%(revenue)s (%(orders)s orders, %(share)s%)"
        self.assertIn(msgid, js_source)
        self.assertNotIn("%(share)s%%", js_source)
        web_translations = code_translations.get_web_translations("omni_core", "vi_VN")
        messages = {item["id"]: item["string"] for item in web_translations["messages"]}
        self.assertIn(msgid, messages)
        self.assertEqual(messages[msgid], "%(revenue)s (%(orders)s đơn, %(share)s%)")
        self.assertNotIn("%(revenue)s (%(orders)s orders, %(share)s%%)", messages)

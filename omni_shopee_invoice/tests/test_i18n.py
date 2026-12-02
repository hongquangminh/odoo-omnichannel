# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,duplicate-code
# pylint: disable=c-extension-no-member
"""Vietnamese acceptance: real XML and XLSX errors, one config field label and one menu."""
from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import ShopeeInvoiceCase
from .invoice_fixtures import build_invoice_xml


@tagged("post_install", "-at_install", "omni_i18n")
class TestVietnamese(ShopeeInvoiceCase):
    """Load the shipped catalog and exercise the user's Vietnamese context."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("vi_VN")
        cls.env["ir.module.module"]._load_module_terms(["omni_shopee_invoice"], ["vi_VN"], overwrite=True)
        cls.env = cls.env(context=dict(cls.env.context, lang="vi_VN"))

    def test_xml_error_is_vietnamese(self):
        with self.assertRaises(UserError) as caught:
            self.env["omni.shopee.fee.invoice"].with_user(self.accountant)._import_xml(
                build_invoice_xml(currency="USD"), "invoice.xml")
        self.assertEqual(str(caught.exception), "Chỉ hỗ trợ hoá đơn VND.")

    def test_itemised_error_is_vietnamese(self):
        invoice = self.make_invoice(itemised=False)
        with self.assertRaises(UserError) as caught:
            invoice.with_user(self.accountant)._import_itemised(b"not-an-xlsx", "bang_ke.xlsx")
        self.assertEqual(str(caught.exception), "Bảng kê không phải tệp Excel .xlsx hợp lệ.")

    def test_config_field_and_menu_are_vietnamese(self):
        label = self.env["omni.store"].fields_get(["shopee_invoice_tax_ids"])["shopee_invoice_tax_ids"]["string"]
        self.assertEqual(label, "Thuế GTGT đầu vào")
        self.assertEqual(self.env.ref("omni_shopee_invoice.menu_shopee_fee_invoice").name, "Hoá đơn phí")

    def _manager_form_pages(self):
        manager = self.env["res.users"].create({
            "name": "I18N Overview Manager", "login": "i18n_overview_manager",
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id, self.env.ref("omni_core.group_omni_manager").id])],
        })
        arch = self.env["omni.store"].with_user(manager).get_view(view_type="form")["arch"]
        return {page.get("name"): page.get("string") for page in etree.fromstring(arch).xpath("//notebook/page")}

    def test_vietnamese_invoice_tab_and_counter(self):
        self.assertEqual(self._manager_form_pages()["shopee_invoice"], "Shopee – Hoá đơn phí")
        fields = self.env["omni.store"].fields_get(["draft_fee_invoice_count"])
        self.assertEqual(fields["draft_fee_invoice_count"]["string"], "Hoá đơn phí nháp")

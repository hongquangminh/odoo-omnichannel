# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from .. import const
from ..exceptions import DenseWindowError, RetryableJobError, ShopeeAuthError, raise_transient_error
from ..shopee_api import ShopeeAPIClient


@tagged("post_install", "-at_install", "omni_i18n")
class TestVietnamese(TransactionCase):
    """Load the shipped catalog and exercise the user's Vietnamese context."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("vi_VN")
        cls.env["ir.module.module"]._load_module_terms(["omni_shopee"], ["vi_VN"], overwrite=True)
        cls.env = cls.env(context=dict(cls.env.context, lang="vi_VN"))

    def test_vietnamese_authorization_error(self):
        store = self.env["omni.store"].create({"name": "I18N Store", "channel": "none"})
        with self.assertRaises(UserError) as caught:
            store.action_shopee_authorize()
        self.assertEqual(str(caught.exception), "Chỉ cửa hàng Shopee mới được uỷ quyền qua Shopee OAuth.")

    def test_vietnamese_field_and_menu(self):
        label = self.env["omni.store"].fields_get(["shopee_auth_state"])["shopee_auth_state"]["string"]
        self.assertEqual(label, "Uỷ quyền shop")
        self.assertEqual(self.env.ref("omni_shopee.menu_omni_shopee_order_import_hold").name, "Nhập đơn giữ mốc")

    def test_held_notice_is_shared_across_languages(self):
        store = self.env["omni.store"].create({"name": "I18N Held Store", "channel": "shopee"})
        store._shopee_notify(const.HOLD_ACTIVITY_SUMMARY, "First note")
        store.with_context(lang="en_US")._shopee_notify(const.HOLD_ACTIVITY_SUMMARY, "Second note")
        activities = self.env["mail.activity"].search([
            ("res_model", "=", "omni.store"), ("res_id", "=", store.id)])
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.summary, "Shopee: nhập đơn bị giữ mốc (cửa sổ dày)")
        store.with_context(lang="en_US")._shopee_close_notice(const.HOLD_ACTIVITY_SUMMARY)
        self.assertFalse(self.env["mail.activity"].search([("id", "in", activities.ids)]))

    def test_bound_and_settings_only_adapter_errors(self):
        store = self.env["omni.store"].create({"name": "I18N API Store", "channel": "shopee"})
        with self.assertRaises(UserError) as caught:
            ShopeeAPIClient(store).get_return_detail("")
        self.assertEqual(str(caught.exception), "Phải có return_sn Shopee.")
        with self.assertRaises(UserError) as caught:
            ShopeeAPIClient({}).get_return_detail("")
        self.assertEqual(str(caught.exception), "Shopee return_sn is required.")
        self.assertEqual(str(ShopeeAuthError("error_auth", env=store.env)),
                         "Shopee từ chối làm mới token (error_auth)")

    def test_dense_window_error_preserves_optional_status(self):
        for status, expected in ((None, "100 đơn trong khoảng"), ("SHIPPED", "100 đơn trạng thái SHIPPED")):
            error = DenseWindowError(10, 11, status, env=self.env)
            self.assertIn(expected, str(error))
            self.assertIn("10..11 (epoch)", str(error))

    def test_transient_error_preserves_job_and_ui_retry_semantics(self):
        with self.assertRaises(UserError) as caught:
            raise_transient_error(self.env, "Lỗi máy chủ. Sẽ thử lại...")
        self.assertEqual(str(caught.exception), "Lỗi máy chủ.")
        with self.assertRaises(RetryableJobError) as caught:
            raise_transient_error(self.env(context=dict(self.env.context, job_uuid="i18n-job")),
                                  "Lỗi máy chủ. Sẽ thử lại...")
        self.assertEqual(str(caught.exception), "Lỗi máy chủ. Sẽ thử lại...")

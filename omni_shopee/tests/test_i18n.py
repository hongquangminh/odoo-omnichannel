# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
import runpy
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import file_path
from odoo.tools.translate import code_translations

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
        self.assertEqual(self.env.ref(const.HOLD_ACTIVITY_TYPE).name, "Shopee: nhập đơn bị giữ mốc (cửa sổ dày)")
        self.assertEqual(self.env.ref(const.HOLD_TECH_ACTIVITY_TYPE).name, "Shopee: cửa sổ dày cần kỹ thuật xử lý")

    def test_held_notice_is_shared_across_languages(self):
        store = self.env["omni.store"].create({"name": "I18N Held Store", "channel": "shopee"})
        store._shopee_notify(const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY, "First note")
        store.with_context(lang="en_US")._shopee_notify(
            const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY, "Second note")
        activities = self.env["mail.activity"].search([
            ("res_model", "=", "omni.store"), ("res_id", "=", store.id)])
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.summary, "Shopee: nhập đơn bị giữ mốc (cửa sổ dày)")
        store.with_context(lang="en_US")._shopee_close_notice(const.HOLD_ACTIVITY_TYPE)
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

    def _check_notice_survives_language_change(self, deactivate):
        store = self.env["omni.store"].create({"name": "Stable Notice", "channel": "shopee"})
        notices = ((const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY),
                   (const.HOLD_TECH_ACTIVITY_TYPE, const.HOLD_TECH_ACTIVITY_SUMMARY))
        for activity_type, summary in notices:
            store._shopee_notify(activity_type, summary, "First reason")
        activities = store.activity_ids
        self.assertEqual(len(activities), 2)
        if deactivate:
            self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
            store = store.with_context(lang="en_US")
        translations = dict(code_translations.get_python_translations("omni_shopee", "vi_VN"))
        translations.update({
            "Shopee: order import checkpoint held (dense window)": "Changed hold translation",
            "Shopee: dense window needs technical attention": "Changed technical translation",
        })
        with patch.dict(code_translations.python_translations, {("omni_shopee", "vi_VN"): translations}):
            for activity_type, summary in notices:
                store._shopee_notify(activity_type, summary, "Second reason")
            self.assertEqual(store.activity_ids, activities)
            for activity_type, summary in notices:
                store._shopee_close_notice(activity_type)
        self.assertFalse(store.activity_ids)

    def test_notice_survives_deactivated_language(self):
        self._check_notice_survives_language_change(deactivate=True)

    def test_notice_survives_changed_translation(self):
        self._check_notice_survives_language_change(deactivate=False)

    def test_upgrade_tags_only_legacy_store_notices(self):
        store = self.env["omni.store"].create({"name": "Legacy Notice", "channel": "shopee"})
        notices = ((const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY),
                   (const.HOLD_TECH_ACTIVITY_TYPE, const.HOLD_TECH_ACTIVITY_SUMMARY))
        for lang in ("en_US", "vi_VN"):
            for _activity_type, summary in notices:
                store.activity_schedule(
                    "mail.mail_activity_data_todo", summary=store.with_context(lang=lang).env._(summary))
        unrelated = store.activity_schedule("mail.mail_activity_data_todo", summary="Unrelated manual reminder")
        activities = store.activity_ids - unrelated
        self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
        store = store.with_context(lang="en_US")
        migrate = runpy.run_path(file_path(
            "omni_shopee/migrations/20.0.1.0.1/post-stable-notice-markers.py"))["migrate"]
        self.env.flush_all()
        migrate(self.env.cr, "20.0.1.0.0")
        migrate(self.env.cr, "20.0.1.0.0")
        for activity_type, summary in notices:
            store._shopee_notify(activity_type, summary, "Another reason")
        self.assertEqual(store.activity_ids, activities | unrelated)
        for activity_type, _summary in notices:
            store._shopee_close_notice(activity_type)
        self.assertEqual(store.activity_ids, unrelated)
        store._shopee_notify(const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY, "New hold")
        self.assertEqual(len(store.activity_ids - unrelated), 1)

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring,duplicate-code
# pylint: disable=c-extension-no-member
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
import runpy
from unittest.mock import Mock, patch

from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import file_path
from odoo.tools.translate import code_translations

from odoo.addons.omni_core.tests.common import (  # pylint: disable=import-error,no-name-in-module
    create_store_without_default_products,
)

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

    def test_shopee_connection_choices(self):
        for view, method in (
            ("view_omni_shopee_auth_wizard_form", "start_oauth"),
            ("view_channel_account_quick_create", "action_shopee_save_and_authorize"),
            ("view_omni_shopee_paste_token_form", "action_save"),
        ):
            form = self.env.ref("omni_shopee." + view)
            for lang, agree, terms in (
                ("en_US", "Agree", ("Shopee Open Platform", "order", "stock", "tracking")),
                ("vi_VN", "Đồng ý", ("Shopee Open Platform", "đơn hàng", "tồn kho", "vận đơn")),
            ):
                with self.subTest(view=view, lang=lang):
                    arch = self.env[form.model].with_context(lang=lang).get_view(form.id, "form")["arch"]
                    root = etree.fromstring(arch)
                    notice = root.xpath("//div[@name='shopee_data_notice']")[0]
                    self.assertEqual(notice.get("role"), "status")
                    for term in terms:
                        self.assertIn(term, "".join(notice.itertext()))
                    button = root.xpath(f"//button[@name='{method}']")[0]
                    self.assertIn(agree, button.get("string"))
                    self.assertEqual(button.get("context"), "{'shopee_data_agreed': True}")
                    self.assertTrue(root.xpath("//button[@special='cancel']"))

    def test_linked_store_hides_legacy_endpoint(self):
        account = self.env["omni.channel.account"].create({
            "channel": "shopee", "partner_id": "test-app", "partner_key": "dummy", "api_endpoint": "test",
        })
        store = self.env["omni.store"].create({
            "name": "Sandbox", "channel": "shopee", "channel_account_id": account.id,
        })
        self.assertEqual(store.shopee_endpoint, "production_singapore")
        self.assertEqual(store._omni_get_adapter()._get_base_url(), const.API_PATHS["test"])
        view = self.env.ref("omni_shopee.view_omni_store_form_shopee")
        for lang, label in (("en_US", "Test"), ("vi_VN", "Kiểm thử")):
            with self.subTest(lang=lang):
                metadata = account.with_context(lang=lang).fields_get(["api_endpoint"])
                self.assertEqual(dict(metadata["api_endpoint"]["selection"])[account.api_endpoint], label)
                arch = etree.fromstring(view.with_context(lang=lang).arch_db)
                endpoint = arch.find(".//field[@name='shopee_endpoint']")
                self.assertEqual(endpoint.get("invisible"), "channel_account_id")

    def test_vietnamese_authorization_error(self):
        store = self.env["omni.store"].create({"name": "I18N Store", "channel": "none"})
        with self.assertRaises(UserError) as caught:
            store.action_shopee_authorize()
        self.assertEqual(str(caught.exception), "Chỉ cửa hàng Shopee mới được uỷ quyền qua Shopee OAuth.")

    def test_vietnamese_field_and_menu(self):
        label = self.env["omni.store"].fields_get(["shopee_auth_state"])["shopee_auth_state"]["string"]
        self.assertEqual(label, "Uỷ quyền shop")
        action = self.env.ref("omni_shopee.action_omni_shopee_paste_token")
        self.assertEqual(action.name, "Dán token truy cập (UAT)")
        self.assertEqual(self.env.ref("omni_shopee.menu_omni_shopee_order_import_hold").name, "Nhập đơn giữ mốc")
        self.assertEqual(self.env.ref(const.HOLD_ACTIVITY_TYPE).name, "Shopee: nhập đơn bị giữ mốc (cửa sổ dày)")
        self.assertEqual(self.env.ref(const.HOLD_TECH_ACTIVITY_TYPE).name, "Shopee: cửa sổ dày cần kỹ thuật xử lý")

    def test_held_notice_is_shared_across_languages(self):
        store = create_store_without_default_products(self.env, {
            "name": "I18N Held Store", "channel": "shopee",
        })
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
        store = create_store_without_default_products(self.env, {
            "name": "Stable Notice", "channel": "shopee",
        })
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
        store = create_store_without_default_products(self.env, {
            "name": "Legacy Notice", "channel": "shopee",
        })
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

    def test_order_notices_ignore_changed_translation_and_disabled_language(self):
        store = self.env["omni.store"].create({"name": "Stable Orders", "channel": "shopee"})
        order = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_store_id": store.id, "omni_external_ref": "STABLE"})
        record = Mock(order_id=order, name="STABLE")
        order._omni_handle_channel_status("IN_CANCEL")
        store._shopee_flag_status_failure(record, "SHIPPED", "Synthetic error")
        activities = order.activity_ids
        self.assertEqual(len(activities), 2)
        translations = dict(code_translations.get_python_translations("omni_shopee", "vi_VN"))
        translations.update({"Shopee Cancellation Request: %(ordersn)s": "Changed request: %(ordersn)s",
                             "Shopee Status Update Error: %(name)s": "Changed status: %(name)s"})
        with patch.dict(code_translations.python_translations, {("omni_shopee", "vi_VN"): translations}):
            order._omni_handle_channel_status("IN_CANCEL")
            store._shopee_flag_status_failure(record, "SHIPPED", "Second error")
        self.assertEqual(order.activity_ids, activities)
        self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
        order.with_context(lang="en_US")._omni_handle_channel_status("IN_CANCEL")
        store.with_context(lang="en_US")._shopee_flag_status_failure(record, "SHIPPED", "Third error")
        self.assertEqual(order.activity_ids, activities)

    def test_upgrade_remaining_notices_preserves_duplicate_notes(self):
        # pylint: disable=too-many-locals
        store = self.env["omni.store"].create({"name": "Legacy Remaining", "channel": "shopee"})
        origin = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_store_id": store.id, "omni_external_ref": "LEGACY"})
        notices = [(origin, key, source, values) for key, source, values in (
            ("shopee_status_update_error", "Shopee Status Update Error: %(name)s", {"name": "LEGACY"}),
            ("shopee_order_cancellation", "Shopee Order Cancellation: %s", "LEGACY"),
            ("shopee_cancellation_request", "Shopee Cancellation Request: %(ordersn)s", {"ordersn": "LEGACY"}),
        )]
        all_activities = self.env["mail.activity"]
        for record, _key, source, values in notices:
            for lang in ("en_US", "vi_VN"):
                template = record.with_context(lang=lang).env._(source)
                activity = record.activity_schedule("mail.mail_activity_data_todo",
                                                    summary=template % values, note="Keep this legacy note")
                all_activities |= activity
        unrelated = origin.activity_schedule("mail.mail_activity_data_todo", summary="Unrelated manual task")
        self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
        migrate = runpy.run_path(file_path(
            "omni_shopee/migrations/20.0.1.0.2/post-stable-activity-keys.py"))["migrate"]
        self.env.flush_all()
        migrate(self.env.cr, "20.0.1.0.1")
        migrate(self.env.cr, "20.0.1.0.1")
        self.assertEqual(len(all_activities.filtered("active")), len(notices))
        for record, key, _source, _values in notices:
            marked = all_activities.filtered(
                lambda act, rec=record, marker=key: (
                    act.res_id == rec.id and act.res_model == rec._name and act.omni_alert_key == marker)
            )
            self.assertEqual(len(marked), 2)
            self.assertEqual(len(marked.filtered("active")), 1)
            self.assertTrue(all("Keep this legacy note" in act.note for act in marked))
        self.assertFalse(unrelated.omni_alert_key)
        self.assertTrue(unrelated.active)

    def _manager_form_pages(self):
        manager = self.env["res.users"].create({
            "name": "I18N Overview Manager", "login": "i18n_overview_manager",
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id, self.env.ref("omni_core.group_omni_manager").id])],
        })
        arch = self.env["omni.store"].with_user(manager).get_view(view_type="form")["arch"]
        return {page.get("name"): page.get("string") for page in etree.fromstring(arch).xpath("//notebook/page")}

    def test_vietnamese_shopee_tabs_and_counter(self):
        pages = self._manager_form_pages()
        self.assertEqual(pages["shopee_connection"], "Kết nối")
        self.assertEqual(pages["shopee_orders"], "Đơn hàng & Giao nhận")
        self.assertEqual(self.env["omni.store"].fields_get(["shopee_held_count"])["shopee_held_count"]["string"],
                         "Lần nhập giữ mốc")

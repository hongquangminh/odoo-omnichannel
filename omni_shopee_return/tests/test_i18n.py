# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring,duplicate-code
# pylint: disable=c-extension-no-member
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
import runpy
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged
from odoo.tools import file_path
from odoo.tools.translate import code_translations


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
        self.assertEqual(self.env.ref("omni_shopee_return.menu_shopee_order_skipped_return").name,
                         "Yêu cầu hoàn chờ đơn gốc")
        label = self.env["mail.message"].fields_get(["omni_shopee_refund_key"])["omni_shopee_refund_key"]["string"]
        self.assertEqual(label, "Khoá cảnh báo tiền hoàn Shopee")

    def test_refund_warning_is_not_duplicated_across_languages(self):
        store = self.env["omni.store"].create({"name": "I18N Return Store", "channel": "shopee"})
        order = self.env["sale.order"].create({"partner_id": self.env.user.partner_id.id})
        for lang in ("vi_VN", "en_US", "vi_VN"):
            store.with_context(lang=lang)._shopee_check_refund_amount_mismatch(order, 123)
        warnings = order.message_ids.filtered(lambda message: "123" in str(message.body))
        self.assertEqual(len(warnings), 1)
        self.assertIn("CẢNH BÁO LỆCH TIỀN HOÀN", str(warnings.body))

    def _check_refund_notice_survives_language_change(self, deactivate):
        store = self.env["omni.store"].create({"name": "Stable Refund", "channel": "shopee"})
        order = self.env["sale.order"].create({"partner_id": self.env.user.partner_id.id})
        store._shopee_check_refund_amount_mismatch(order, 123)
        warnings = order.message_ids.filtered(lambda message: "123" in str(message.body))
        self.assertEqual(len(warnings), 1)
        if deactivate:
            self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
            store = store.with_context(lang="en_US")
        translations = dict(code_translations.get_python_translations("omni_shopee_return", "vi_VN"))
        for source in list(translations):
            if "REFUND AMOUNT MISMATCH WARNING" in source:
                translations[source] = ("Changed warning: refund %(refund)s, currency %(currency)s, "
                                        "total %(total)s.")
        with patch.dict(code_translations.python_translations, {("omni_shopee_return", "vi_VN"): translations}):
            store._shopee_check_refund_amount_mismatch(order, 123)
        self.assertEqual(order.message_ids.filtered(lambda message: "123" in str(message.body)), warnings)
        store._shopee_check_refund_amount_mismatch(order, 456)
        self.assertEqual(len(order.message_ids.filtered(lambda message: "456" in str(message.body))), 1)

    def test_refund_notice_survives_deactivated_language(self):
        self._check_refund_notice_survives_language_change(deactivate=True)

    def test_refund_notice_survives_changed_translation(self):
        self._check_refund_notice_survives_language_change(deactivate=False)

    def test_upgrade_tags_only_legacy_refund_notifications(self):
        store = self.env["omni.store"].create({"name": "Legacy Refund", "channel": "shopee"})
        origin = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_store_id": store.id})
        # Real Shopee return orders carry no store; they reach it through the origin order.
        order = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_store_id": False, "omni_is_return": True,
            "omni_return_origin_id": origin.id, "omni_shopee_return_sn": "LEGACY-RET-1"})
        for lang, amount in (("en_US", 123), ("vi_VN", 456)):
            store.with_context(lang=lang)._shopee_check_refund_amount_mismatch(order, amount)
        warnings = order.message_ids.filtered("omni_shopee_refund_key")
        self.assertEqual(len(warnings), 2)
        warnings.write({"omni_shopee_refund_key": False})
        unrelated = order.message_post(body=warnings[0].body, message_type="comment", subtype_xmlid="mail.mt_comment")
        self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
        store = store.with_context(lang="en_US")
        migrate = runpy.run_path(file_path(
            "omni_shopee_return/migrations/20.0.1.0.1/post-stable-notice-markers.py"))["migrate"]
        self.env.flush_all()
        migrate(self.env.cr, "20.0.1.0.0")
        migrate(self.env.cr, "20.0.1.0.0")
        for amount in (123.0, 456.0):
            store._shopee_check_refund_amount_mismatch(order, amount)
        self.assertEqual(order.message_ids.filtered("omni_shopee_refund_key"), warnings)
        self.assertFalse(unrelated.omni_shopee_refund_key)

    def test_upgrade_remaining_notices_preserves_duplicate_notes(self):
        # pylint: disable=too-many-locals
        store = self.env["omni.store"].create({"name": "Legacy Remaining", "channel": "shopee"})
        origin = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_store_id": store.id, "omni_external_ref": "LEGACY"})
        notices = [(origin, "shopee_return_mismatch:" + sn, "Shopee Cancellation/Return Mismatch: %s", sn)
                   for sn in ("RET-A", "RET-B")]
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
            "omni_shopee_return/migrations/20.0.1.0.2/post-stable-activity-keys.py"))["migrate"]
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

    def test_vietnamese_return_counter(self):
        fields = self.env["omni.store"].fields_get(["return_awaiting_count"])
        self.assertEqual(fields["return_awaiting_count"]["string"], "Yêu cầu hoàn đang chờ")

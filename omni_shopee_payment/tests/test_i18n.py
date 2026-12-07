# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring,duplicate-code
# pylint: disable=c-extension-no-member
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
import runpy
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import file_path, mute_logger
from odoo.tools.translate import code_translations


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
        self.assertEqual(self.env.ref("omni_shopee_payment.menu_shopee_escrow").name, "Đối soát escrow")
        self.assertEqual(self.env.ref("omni_shopee_payment.activity_type_escrow_posting_error").name,
                         "Lỗi hạch toán escrow Shopee")

    @mute_logger("odoo.addons.omni_shopee_payment.models.omni_shopee_escrow")
    def test_posting_error_activity_is_shared_across_languages(self):
        store = self.env["omni.store"].create({"name": "I18N Escrow Store", "channel": "shopee"})
        escrow = self.env["omni.shopee.escrow"].create({
            "store_id": store.id, "order_sn": "I18N-ESCROW-DEDUPE",
        })
        with patch.object(type(escrow), "_try_post", side_effect=UserError("Synthetic posting failure")):
            for lang in ("vi_VN", "en_US", "vi_VN"):
                escrow.with_context(lang=lang)._shopee_post_from_backlog()
        self.assertEqual(len(escrow.activity_ids), 1)
        self.assertEqual(escrow.activity_ids.summary,
                         "Lỗi hạch toán escrow Shopee: I18N-ESCROW-DEDUPE")

    @mute_logger("odoo.addons.omni_shopee_payment.models.omni_shopee_escrow")
    def _check_posting_notice_survives_language_change(self, deactivate):
        store = self.env["omni.store"].create({"name": "Stable Escrow", "channel": "shopee"})
        escrow = self.env["omni.shopee.escrow"].create({"store_id": store.id, "order_sn": "STABLE-ESCROW"})
        with patch.object(type(escrow), "_try_post", side_effect=UserError("Synthetic posting failure")):
            escrow._shopee_post_from_backlog()
            activities = escrow.activity_ids
            self.assertEqual(len(activities), 1)
            if deactivate:
                self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
                escrow = escrow.with_context(lang="en_US")
            translations = dict(code_translations.get_python_translations("omni_shopee_payment", "vi_VN"))
            translations["Shopee Escrow Posting Error: %s"] = "Changed posting translation: %s"
            with patch.dict(code_translations.python_translations, {("omni_shopee_payment", "vi_VN"): translations}):
                escrow._shopee_post_from_backlog()
            self.assertEqual(escrow.activity_ids, activities)

    def test_posting_notice_survives_deactivated_language(self):
        self._check_posting_notice_survives_language_change(deactivate=True)

    def test_posting_notice_survives_changed_translation(self):
        self._check_posting_notice_survives_language_change(deactivate=False)

    @mute_logger("odoo.addons.omni_shopee_payment.models.omni_shopee_escrow")
    def test_upgrade_tags_only_legacy_escrow_notices(self):
        store = self.env["omni.store"].create({"name": "Legacy Escrow", "channel": "shopee"})
        escrow = self.env["omni.shopee.escrow"].create({"store_id": store.id, "order_sn": "LEGACY-ESCROW"})
        for lang in ("en_US", "vi_VN"):
            escrow.activity_schedule("mail.mail_activity_data_todo", summary=escrow.with_context(lang=lang).env._(
                "Shopee Escrow Posting Error: %s", escrow.order_sn))
        unrelated = escrow.activity_schedule("mail.mail_activity_data_todo", summary="Unrelated accounting reminder")
        activities = escrow.activity_ids
        self.env["res.lang"].with_context(lang="en_US").search([("code", "=", "vi_VN")]).active = False
        escrow = escrow.with_context(lang="en_US")
        migrate = runpy.run_path(file_path(
            "omni_shopee_payment/migrations/20.0.1.0.1/post-stable-notice-markers.py"))["migrate"]
        self.env.flush_all()
        migrate(self.env.cr, "20.0.1.0.0")
        migrate(self.env.cr, "20.0.1.0.0")
        with patch.object(type(escrow), "_try_post", side_effect=UserError("Synthetic posting failure")):
            escrow._shopee_post_from_backlog()
        self.assertEqual(escrow.activity_ids, activities)
        self.assertEqual(unrelated.activity_type_id, self.env.ref("mail.mail_activity_data_todo"))
        self.assertEqual((activities - unrelated).mapped("activity_type_id"),
                         self.env.ref("omni_shopee_payment.activity_type_escrow_posting_error"))

    @mute_logger("odoo.addons.omni_shopee_payment.models.omni_store_payment")
    def test_dense_discovery_alert_is_vietnamese(self):
        from ..models.omni_store_payment import EscrowListingIncomplete  # pylint: disable=import-outside-toplevel
        store = self.env["omni.store"].create({
            "name": "Dense escrow", "channel": "shopee", "shopee_escrow_start_date": "2026-09-01"})
        with patch.object(type(store), "_shopee_escrow_list_window", side_effect=EscrowListingIncomplete()):
            self.assertFalse(store._shopee_escrow_discovery())
        activity = store.activity_ids.filtered(lambda act: act.omni_alert_key == "shopee_escrow_discovery_stalled")
        self.assertEqual(activity.summary, "Cần xử lý luồng tìm escrow Shopee")
        self.assertIn("Liên hệ hỗ trợ kỹ thuật", str(activity.note))

    def test_upgrade_remaining_notices_preserves_duplicate_notes(self):
        # pylint: disable=too-many-locals
        store = self.env["omni.store"].create({"name": "Legacy Remaining", "channel": "shopee"})
        origin = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_store_id": store.id, "omni_external_ref": "LEGACY"})
        escrow = self.env["omni.shopee.escrow"].create({"store_id": store.id, "order_sn": "LEGACY"})
        order = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id, "omni_is_return": True,
            "omni_return_origin_id": origin.id, "omni_shopee_return_sn": "LEGACY-RETURN"})
        notices = [
            (escrow, "shopee_post_release_return", "Return after escrow %s was settled", "LEGACY"),
            (order, "shopee_credit_note_creation_error",
             "Shopee Return Credit Note Creation Error: %s", "LEGACY-RETURN"),
        ]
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
            "omni_shopee_payment/migrations/20.0.1.0.2/post-stable-activity-keys.py"))["migrate"]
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

    def test_vietnamese_payment_tab_menu_and_counter(self):
        self.assertEqual(self._manager_form_pages()["shopee_payment"], "Thanh toán")
        self.assertEqual(self.env.ref("omni_shopee_payment.menu_shopee_marketplace_accounting").name, "Sàn Shopee")
        self.assertEqual(self.env["omni.store"].fields_get(["escrow_review_count"])["escrow_review_count"]["string"],
                         "Escrow cần xem xét")

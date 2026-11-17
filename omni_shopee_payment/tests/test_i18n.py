# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
import runpy
from unittest.mock import patch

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
        self.assertEqual(self.env.ref("omni_shopee_payment.menu_shopee_escrow_accounting").name, "Đối soát escrow")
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
        self.assertEqual(store.activity_ids.summary, "Cần xử lý luồng tìm escrow Shopee")
        self.assertIn("Liên hệ hỗ trợ kỹ thuật", str(store.activity_ids.note))

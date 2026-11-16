# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Vietnamese acceptance through real ORM errors, field metadata and menus."""
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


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

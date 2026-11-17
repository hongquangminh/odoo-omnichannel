# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access
"""Connector signature contract at the core trust boundary."""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from ..controllers.webhook_base import WebhookBaseController


@tagged("post_install", "-at_install")
class TestWebhookContract(TransactionCase):
    """Contract violations fail closed without exposing request data."""

    def test_bytes_contract_and_legacy_connector_failure(self):
        """Reject strings before the hook and a stale hook's encode failure silently."""
        controller = WebhookBaseController()
        for raw in ("secret", bytearray(b"secret"), None):
            with self.subTest(raw_type=type(raw)), \
                 patch.object(controller, "_get_raw_body", return_value=raw), \
                 patch.object(controller, "_verify_channel_signature", return_value=True) as verify, \
                 self.assertNoLogs("odoo.addons.omni_core", level="DEBUG"):
                self.assertFalse(controller._omni_check_signature(None, "signature"))
                verify.assert_not_called()
        with patch.object(controller, "_get_raw_body", return_value=b"secret"), \
             patch.object(controller, "_verify_channel_signature", side_effect=AttributeError("encode")), \
             self.assertNoLogs("odoo.addons.omni_core", level="DEBUG"):
            self.assertFalse(controller._omni_check_signature(None, "signature"))

    def test_core_enforces_utf8_after_authentication(self):
        """Even a hook accepting everything cannot admit invalid UTF-8."""
        controller = WebhookBaseController()
        with patch.object(controller, "_get_raw_body", return_value=b"\xffPRIVATE"), \
             patch.object(controller, "_verify_channel_signature", return_value=True) as verify, \
             self.assertNoLogs("odoo.addons.omni_core", level="DEBUG"):
            self.assertFalse(controller._omni_check_signature(None, "signature"))
            verify.assert_called_once_with(None, b"\xffPRIVATE", "signature")

    def test_signing_message_preserves_bytes_and_rejects_delimiter(self):
        """The URL delimiter must be unambiguous; the body is never decoded."""
        controller = WebhookBaseController()
        self.assertEqual(controller._omni_signing_message("https://example.test/hook", b"\xff|body"),
                         b"https://example.test/hook|\xff|body")
        for url in ("https://example.test/hook?a=|", "https://example.test/|hook"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                controller._omni_signing_message(url, b"body")

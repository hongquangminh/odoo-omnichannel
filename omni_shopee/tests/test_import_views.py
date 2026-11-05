# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals
# pylint: disable=broad-exception-caught,c-extension-no-member
from lxml import etree

from .import_reliability_common import ImportCase


class TestImportViews(ImportCase):

    def test_held_banner_button_is_for_managers_and_opens_this_stores_holds(self):
        """Review of 9.5b, m9: the hold menu and ACL are manager-only, so the button is too; it lists the holds
        of this store, not of every store."""
        arch = etree.fromstring(self.env.ref('omni_shopee.view_omni_store_form_shopee').arch)
        button = arch.xpath("//button[@name='action_shopee_open_holds']")
        self.assertEqual(len(button), 1)
        self.assertEqual(button[0].get('type'), 'object')
        self.assertEqual(button[0].get('groups'), 'omni_core.group_omni_manager')
        action = self.integration.action_shopee_open_holds()
        self.assertEqual(action['res_model'], 'omni.shopee.import.hold')
        self.assertIn(('store_id', '=', self.integration.id), action['domain'])

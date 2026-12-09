# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals
# pylint: disable=broad-exception-caught,c-extension-no-member
from lxml import etree

from .import_reliability_common import ImportCase


class TestImportViews(ImportCase):

    def test_import_hold_search_and_empty_state(self):
        action = self.env.ref('omni_shopee.action_omni_shopee_order_import_hold')
        view = self.env.ref('omni_shopee.view_omni_shopee_order_import_hold_search')
        self.assertEqual(action.search_view_id, view)
        self.assertIn('No import holds', action.help)
        self.assertIn('Shopee records dense order-import windows here when they need recovery.', action.help)
        search = etree.fromstring(self.env[action.res_model].get_view(view.id, 'search')['arch'])
        self.assertIsNotNone(search.find("field[@name='store_id']"))
        self.assertIsNotNone(search.find("field[@name='run_id']"))
        self.assertEqual(search.xpath("filter[@name='held']/@domain"), ["[('state', '=', 'held')]"])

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

    def test_shopee_auth_badge_legend_and_copy_widget(self):
        store_arch = etree.fromstring(self.env['omni.store'].with_user(self.manager_a).get_view(view_type='form')['arch'])
        badge = store_arch.xpath("//page[@name='shopee_connection']//field[@name='shopee_auth_state']")
        self.assertEqual(len(badge), 1)
        self.assertEqual(badge[0].get('widget'), 'badge')
        self.assertEqual(len(store_arch.xpath("//div[@name='shopee_auth_legend']")), 1)

        skip_arch = etree.fromstring(self.env['omni.shopee.order.skipped'].get_view(view_type='form')['arch'])
        order_sn = skip_arch.xpath("//div[contains(@class, 'oe_title')]//field[@name='order_sn']")
        self.assertEqual(len(order_sn), 1)
        self.assertEqual(order_sn[0].get('widget'), 'CopyClipboardChar')

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals
# pylint: disable=broad-exception-caught,c-extension-no-member
from datetime import timedelta

from lxml import etree

from odoo import fields
from odoo.tools.safe_eval import safe_eval

from .import_reliability_common import ImportCase


class TestImportViews(ImportCase):

    def test_kanban_sync_orders_respects_import_hold(self):
        view = self.env['omni.store'].with_user(self.user_a).get_view(view_type='kanban')
        arch = etree.fromstring(view['arch'])
        self.assertTrue(arch.xpath("/kanban/field[@name='shopee_import_is_held']"))
        conditions = arch.xpath("//footer//button[@name='action_omni_import_orders_now']/@invisible")
        self.assertEqual(len(conditions), 1)
        for enabled in (True, False):
            for held in (True, False):
                with self.subTest(enabled=enabled, held=held):
                    values = {'is_order_import_enabled': enabled, 'shopee_import_is_held': held}
                    self.assertEqual(safe_eval(conditions[0], values), not enabled or held)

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

    def test_auth_warning_reauthorize_button(self):
        view = self.env.ref('omni_shopee.view_omni_store_form_shopee')
        button = (
            "//div[@role='alert' and contains(@class, 'alert-warning') and contains(@invisible, 'shopee_auth_state')]"
            "/button[@name='action_shopee_authorize' and @type='object' and @string='Re-authorize']"
        )
        self.assertEqual(etree.fromstring(view.arch).xpath(button + '/@groups'), ['omni_core.group_omni_manager'])
        for user, expected in ((self.manager_a, 1), (self.user_a, 0)):
            with self.subTest(user=user.login):
                form = self.env['omni.store'].with_user(user).get_view(view_type='form')
                self.assertEqual(len(etree.fromstring(form['arch']).xpath(button)), expected)

    def test_shopee_auth_badge_legend_and_copy_widget(self):
        store_view = self.env['omni.store'].with_user(self.manager_a).get_view(view_type='form')
        store_arch = etree.fromstring(store_view['arch'])
        badge = store_arch.xpath("//page[@name='shopee_connection']//field[@name='shopee_auth_state']")
        self.assertEqual(len(badge), 1)
        self.assertEqual(badge[0].get('widget'), 'badge')
        self.assertEqual(len(store_arch.xpath("//div[@name='shopee_auth_legend']")), 1)

        skip_arch = etree.fromstring(self.env['omni.shopee.order.skipped'].get_view(view_type='form')['arch'])
        order_sn = skip_arch.xpath("//div[contains(@class, 'oe_title')]//field[@name='order_sn']")
        self.assertEqual(len(order_sn), 1)
        self.assertEqual(order_sn[0].get('widget'), 'CopyClipboardChar')

    def test_systray_shopee_status_levels(self):
        """Authorization and manager-visible holds determine the Shopee menu status."""
        def status_for(user):
            """Read this shop's level and message through the public systray method."""
            statuses = self.env['omni.store'].with_user(user).omni_systray_status()
            status = next(item for item in statuses if item['id'] == self.integration.id)
            return status['level'], status['message']

        now = fields.Datetime.now()
        for expiry, expected in (
            (now - timedelta(days=1), ('danger', 'Shop authorization expired')),
            (now + timedelta(days=1), ('warning', 'Shop authorization expiring soon')),
            (False, ('warning', 'Shop authorization not checked')),
        ):
            with self.subTest(expiry=expiry):
                self.integration.shopee_auth_expire_datetime = expiry
                self.assertEqual(status_for(self.user_a), expected)

        self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': self.integration.id, 'run_id': 'systray', 't0': 1, 'time_from': 1, 'state': 'held',
        })
        self.assertEqual(status_for(self.manager_a), ('danger', '1 held import(s)'))
        self.assertEqual(status_for(self.user_a), ('warning', 'Shop authorization not checked'))
        self.integration.shopee_auth_expire_datetime = now - timedelta(days=1)
        self.assertEqual(status_for(self.manager_a), ('danger', 'Shop authorization expired'))

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Mapping navigation, search domains and linked record permissions."""
from ast import literal_eval

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import tagged

from .common import OmniCase


PRODUCTS = [("res_model", "in", ("product.template", "product.product"))]
ORDERS = [("res_model", "=", "sale.order")]
CATEGORIES = [("res_model", "=", "product.category")]
ATTRIBUTES = [("res_model", "in", ("product.attribute", "product.attribute.value"))]


@tagged("post_install", "-at_install")
class TestExternalMappingViews(OmniCase):
    """Exercise the mapping screens as an Omnichannel user."""

    def _mapping(self, model, record_id):
        return self.env["omni.external.mapping"].create({
            "store_id": self.store.id, "code": f"sample-{record_id}", "res_model": model, "res_id": record_id,
        }).with_user(self.user_a)

    def _view_arch(self, view_type):
        view = self.env.ref(f"omni_core.view_omni_external_mapping_{view_type}")
        mappings = self.env["omni.external.mapping"].with_user(self.user_a)
        return etree.fromstring(mappings.get_view(view.id, view_type)["arch"])

    def test_mapping_views(self):
        """The user can copy identifiers and open a linked record from either view."""
        for view_type in ("list", "form"):
            with self.subTest(view_type=view_type):
                arch = self._view_arch(view_type)
                self.assertEqual(set(arch.xpath("//field[@widget='CopyClipboardChar']/@name")), {"code", "reference"})
                self.assertTrue(arch.xpath("//button[@name='action_open_odoo_record'][@type='object']"))

    def test_mapping_target_is_readonly_for_staff(self):
        """Staff read what a code points to; only managers get editable fields."""
        view = self.env.ref("omni_core.view_omni_external_mapping_form")
        for user, locked in ((self.user_a, True), (self.manager_a, False)):
            mappings = self.env["omni.external.mapping"].with_user(user)
            arch = etree.fromstring(mappings.get_view(view.id, "form")["arch"])
            for name in ("store_id", "res_model", "res_id", "code", "reference", "parent_id"):
                with self.subTest(user=user.login, field=name):
                    nodes = arch.xpath(f"//field[@name='{name}']")
                    self.assertEqual(len(nodes), 1)
                    self.assertEqual(bool(nodes[0].get("readonly")), locked)

    def test_mapping_search(self):
        """Search fields, model filters and grouping survive view postprocessing."""
        arch = self._view_arch("search")
        self.assertTrue({"code", "reference", "name", "res_model", "store_id"} <= set(arch.xpath("field/@name")))
        self.assertEqual({node.get("string"): literal_eval(node.get("domain")) for node in arch.findall("filter")}, {
            "Products & Variants": PRODUCTS, "Orders": ORDERS, "Categories": CATEGORIES, "Attributes": ATTRIBUTES,
        })
        groups = arch.xpath("group/filter/@context")
        self.assertEqual({literal_eval(context)["group_by"] for context in groups}, {"res_model", "store_id"})

    def test_mapping_actions(self):
        """Each menu action limits its list to the intended Odoo models."""
        search = self.env.ref("omni_core.view_omni_external_mapping_search")
        for suffix, name, domain in (
            ("mapping", "All Mappings", []),
            ("mapping_products", "Product Mappings", [("res_model", "=", "product.template")]),
            ("mapping_variants", "Product Variant Mappings", [("res_model", "=", "product.product")]),
            ("mapping_categories", "Category Mappings", CATEGORIES),
            ("mapping_orders", "Order Mappings", ORDERS),
            ("mapping_attributes", "Attribute Mappings", ATTRIBUTES),
            ("records_products", "External Products & Variants", PRODUCTS),
        ):
            with self.subTest(action=suffix):
                action = self.env.ref(f"omni_core.action_omni_external_{suffix}")
                self.assertEqual((action.name, action.res_model, action.view_mode),
                                 (name, "omni.external.mapping", "list,form"))
                self.assertEqual(literal_eval(action.domain or "[]"), domain)
                self.assertEqual(action.search_view_id, search)
                self.assertTrue(action.help)

    def test_external_and_mapping_menus(self):
        """Both sections expose the specified destinations in sequence."""
        root = self.env.ref("omni_core.menu_omni_root")
        groups = self.env.ref("omni_core.group_omni_user") | self.env.ref("omni_core.group_omni_manager")
        for section, name, sequence, entries in (
            ("external_records", "External Records", 14, (
                ("external_records_orders", "External Orders", "input_record"),
                ("external_records_products", "External Products & Variants", "external_records_products"),
                ("external_records_order_states", "External Order States", "order_state"),
                ("external_records_store_locations", "External Store Locations", "store_location"),
            )),
            ("mappings", "Mappings", 16, (
                ("mapping_all", "All Mappings", "external_mapping"),
                ("mapping_products", "Products", "external_mapping_products"),
                ("mapping_variants", "Product Variants", "external_mapping_variants"),
                ("mapping_categories", "Categories", "external_mapping_categories"),
                ("mapping_orders", "Orders", "external_mapping_orders"),
                ("mapping_attributes", "Attributes", "external_mapping_attributes"),
            )),
        ):
            parent = self.env.ref(f"omni_core.menu_omni_{section}")
            self.assertEqual((parent.parent_id, parent.name, parent.sequence, parent.group_ids),
                             (root, name, sequence, groups))
            for index, (menu_id, label, action_id) in enumerate(entries, 1):
                menu = self.env.ref(f"omni_core.menu_omni_{menu_id}")
                self.assertEqual((menu.parent_id, menu.name, menu.sequence), (parent, label, index * 10))
                self.assertEqual(menu.action, self.env.ref(f"omni_core.action_omni_{action_id}"))

    def test_open_linked_record(self):
        """A readable link opens the exact record in the current window."""
        mapping = self._mapping("omni.store", self.store.id)
        self.assertEqual(mapping.action_open_odoo_record(), {
            "type": "ir.actions.act_window", "res_model": "omni.store",
            "res_id": self.store.id, "view_mode": "form", "target": "current",
        })

    def test_incomplete_and_stale_links(self):
        """Invalid identifiers and missing targets produce distinct user messages."""
        for model, record_id in (("omni.store", 0), ("omni.missing.model", self.store.id)):
            mapping = self._mapping(model, record_id)
            with self.assertRaisesRegex(UserError, "The linked Odoo record could not be found"):
                mapping.action_open_odoo_record()
        mapping = self._mapping("omni.store", -1)
        with self.assertRaisesRegex(UserError, "The linked Odoo record no longer exists"):
            mapping.action_open_odoo_record()

    def test_open_requires_target_read_access(self):
        """A visible mapping cannot grant model access or bypass target company rules."""
        account = self.env["omni.channel.account"].create({"name": "Mapped Account"})
        mapping = self._mapping("omni.channel.account", account.id)
        with self.assertRaises(AccessError):
            mapping.action_open_odoo_record()
        manager_mapping = mapping.with_user(self.manager_a)
        self.assertEqual(manager_mapping.action_open_odoo_record()["res_id"], account.id)
        account.company_id = self.company_b
        with self.assertRaises(AccessError):
            manager_mapping.action_open_odoo_record()

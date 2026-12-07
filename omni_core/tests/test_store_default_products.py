# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring
"""Default service products through the store create entry point."""
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.sql_db import db_connect
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


_PRODUCT_CODES = {
    "fallback_product_id": "OMNI_FALLBACK",
    "discount_product_id": "OMNI_DISCOUNT",
    "shipping_product_id": "OMNI_SHIPPING",
}
_ALERT_KEY = "omni_default_products_created"


@tagged("post_install", "-at_install")
class TestStoreDefaultProducts(TransactionCase):
    """Verify product settings, reuse, company isolation and accounting activities."""

    def _store(self, **vals):
        return self.env["omni.store"].create({"name": "Default Products Store", **vals})

    def _products(self, store):
        return store.env["product.product"].browse([store[field].id for field in _PRODUCT_CODES])

    def _product_count(self, env, company):
        return env["product.product"].search_count([
            ("company_id", "=", company.id), ("default_code", "in", list(_PRODUCT_CODES.values())),
        ])

    def _alerts(self, stores):
        return stores.activity_ids.filtered(lambda activity: activity.omni_alert_key == _ALERT_KEY)

    def _tax(self):
        tax = self.env["account.tax"].create({
            "name": "Default Products Tax", "type_tax_use": "sale", "amount": 5,
        })
        self.env.company.account_sale_tax_id = tax
        return tax

    def test_01_creates_three_service_products(self):
        store = self._store()
        for field, code in _PRODUCT_CODES.items():
            product = store[field]
            self.assertEqual(product.default_code, code)
            self.assertEqual(product.company_id, store.company_id)
            self.assertEqual(product.type, "service")
            self.assertTrue(product.sale_ok)
            self.assertFalse(product.purchase_ok)

    def test_02_reuses_the_same_products(self):
        first = self._store()
        second = self._store()
        for field in _PRODUCT_CODES:
            self.assertEqual(second[field], first[field])
        self.assertEqual(self._product_count(self.env, first.company_id), 3)

    def test_03_uses_separate_products_per_company(self):
        first = self._store()
        company = self.env["res.company"].create({"name": "Default Products Other Company"})
        second = self._store(company_id=company.id)
        for field in _PRODUCT_CODES:
            self.assertEqual(second[field].company_id, company)
            self.assertNotEqual(second[field], first[field])

    def test_04_empty_tax_creates_activity(self):
        self.env.company.account_sale_tax_id = False
        store = self._store()
        for product in self._products(store):
            self.assertFalse(product.taxes_id)
        activity = self._alerts(store)
        self.assertEqual(len(activity), 1)
        self.assertIn("account_sale_tax_id", activity.note)

    def test_05_sets_company_sale_tax(self):
        tax = self._tax()
        store = self._store()
        for product in self._products(store):
            self.assertEqual(product.taxes_id, tax)
        self.assertIn(tax.name, self._alerts(store).note)

    def test_06_preserves_supplied_products(self):
        supplied = self.env["product.product"].create({"name": "Supplied Service", "type": "service"})
        store = self._store(fallback_product_id=supplied.id)
        self.assertEqual(store.fallback_product_id, supplied)
        self.assertEqual(store.discount_product_id.default_code, "OMNI_DISCOUNT")
        complete = self._store(**dict.fromkeys(_PRODUCT_CODES, supplied.id))
        for field in _PRODUCT_CODES:
            self.assertEqual(complete[field], supplied)
        self.assertFalse(self._alerts(complete))

    def test_07_alerts_only_on_the_store_that_creates_products(self):
        first = self._store()
        second = self._store()
        alerts = self._alerts(first | second)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts.res_id, first.id)
        self.assertEqual(alerts.activity_type_id, self.env.ref("mail.mail_activity_data_warning"))
        self.assertEqual(alerts.user_id, self.env.user)

    def test_08_ignores_archived_product(self):
        archived = self.env["product.product"].create({
            "name": "Archived Service", "default_code": "OMNI_FALLBACK",
            "company_id": self.env.company.id, "active": False, "type": "service",
        })
        store = self._store()
        self.assertNotEqual(store.fallback_product_id, archived)
        self.assertEqual(store.fallback_product_id.default_code, archived.default_code)
        self.assertTrue(store.fallback_product_id.active)

    @mute_logger("odoo.sql_db")
    def test_09_conflict_from_a_stale_snapshot_reports_user_error(self):
        # Use real cursors because registry test cursors share the test transaction.
        db = db_connect(self.env.cr.dbname)
        company = self.env.ref("base.main_company")
        context = {"allowed_company_ids": company.ids}
        with db.cursor() as stale_cr, db.cursor() as winner_cr:
            stale = self.env(cr=stale_cr, context=context, su=True)
            winner = self.env(cr=winner_cr, context=context, su=True)
            self.assertEqual(self._product_count(stale, company), 0)
            store = winner["omni.store"].create({"name": "Winning Store"})
            templates = self._products(store).product_tmpl_id
            self.addCleanup(self._cleanup_winner, db, context, store.id, templates.ids)
            winner_cr.commit()

            self.assertEqual(self._product_count(stale, company), 0)
            with self.assertRaisesRegex(UserError, "being set up by another request") as caught:
                stale["omni.store"].create({"name": "Losing Store"})
            self.assertEqual(
                caught.exception.__cause__.diag.constraint_name, "product_template_omni_default_product_code_uniq",
            )
            self.assertFalse(stale["omni.store"].search([("name", "=", "Losing Store")]))
            stale_cr.rollback()

        with db.cursor() as cr:
            env = self.env(cr=cr, context=context, su=True)
            self.assertEqual(self._product_count(env, company), 3)
            self.assertTrue(env["omni.store"].browse(store.id).exists())
            self.assertFalse(env["omni.store"].search([("name", "=", "Losing Store")]))

    def _cleanup_winner(self, db, context, store_id, template_ids):
        with db.cursor() as cr:
            env = self.env(cr=cr, context=context, su=True)
            env["omni.store"].browse(store_id).exists().unlink()
            env["product.template"].browse(template_ids).exists().unlink()

    def test_10_manager_can_manage_products_and_create_store_defaults(self):
        tax = self._tax()
        product = self.env["product.product"].create({"name": "Readable Service", "type": "service"})
        manager = self.env["res.users"].create({
            "name": "Default Products Manager", "login": "default_products_manager",
            "group_ids": [Command.set([self.env.ref("omni_core.group_omni_manager").id])],
        })
        products = self.env["product.product"].with_user(manager)
        taxes = self.env["account.tax"].with_user(manager)
        self.assertEqual(products.search([("id", "=", product.id)]).name, product.name)
        self.assertEqual(taxes.search([("id", "=", tax.id)]).name, tax.name)
        direct_product = products.create({"name": "Direct Create"})
        direct_product.write({"name": "Direct Write"})
        self.assertEqual(direct_product.name, "Direct Write")

        reader = self.env["res.users"].create({
            "name": "Default Products Reader", "login": "default_products_reader",
            "group_ids": [Command.set([self.env.ref("omni_core.group_omni_user").id])],
        })
        with self.assertRaises(AccessError):
            products.with_user(reader).create({"name": "Direct Create"})
        with self.assertRaises(AccessError):
            direct_product.with_user(reader).write({"name": "Direct Write"})

        store = self.env["omni.store"].with_user(manager).create({"name": "Manager Store"})
        for field, code in _PRODUCT_CODES.items():
            self.assertEqual(store[field].default_code, code)
            self.assertEqual(store[field].taxes_id, tax)

    def test_11_applies_to_channel_none(self):
        store = self._store(channel="none", **dict.fromkeys(_PRODUCT_CODES, False))
        self.assertEqual(store.channel, "none")
        for field, code in _PRODUCT_CODES.items():
            self.assertEqual(store[field].default_code, code)

    def test_12_reuses_products_in_a_single_batch(self):
        first, second = self.env["omni.store"].create([{"name": "Batch First"}, {"name": "Batch Second"}])
        for field in _PRODUCT_CODES:
            self.assertEqual(first[field], second[field])
        self.assertEqual(self._alerts(first | second).res_id, first.id)

    def _service(self, name, **vals):
        return self.env["product.product"].create({
            "name": name, "type": "service", "company_id": False, **vals,
        })

    def test_13_prefers_active_store_product_over_standard_code(self):
        custom = self._service("Custom Fallback")
        self._store(state="active", fallback_product_id=custom.id)
        second = self._store()
        self.assertEqual(second.fallback_product_id, custom)
        self.assertEqual(self._product_count(self.env, second.company_id), 2)
        self.assertFalse(self._alerts(second))

        self._service("Standard Fallback", company_id=second.company_id.id, default_code="OMNI_FALLBACK")
        self.assertEqual(self._store().fallback_product_id, custom)

    def test_14_ignores_inactive_store_and_archived_store_product(self):
        custom = self._service("Custom Fallback")
        self._store(state="inactive", fallback_product_id=custom.id)

        archived = self._service("Archived Fallback")
        self._store(state="active", fallback_product_id=archived.id)
        archived.active = False

        standard = self._service("Standard Fallback", company_id=self.env.company.id, default_code="OMNI_FALLBACK")
        store = self._store()
        self.assertEqual(store.fallback_product_id, standard)
        self.assertFalse(self._alerts(store))

    def test_15_ignores_store_in_another_company(self):
        company = self.env["res.company"].create({"name": "Other Store Company"})
        custom = self._service("Shared Custom Fallback")
        self._store(state="active", company_id=company.id, fallback_product_id=custom.id)

        store = self._store()
        self.assertEqual(store.fallback_product_id.default_code, "OMNI_FALLBACK")
        self.assertEqual(store.fallback_product_id.company_id, store.company_id)

    def test_16_uses_oldest_eligible_store_for_each_field(self):
        first = self._store(
            state="active",
            fallback_product_id=self._service("Oldest Fallback", company_id=self.env.company.id).id,
            discount_product_id=self._service("Old Discount").id,
        )
        second = self._store(
            state="active",
            fallback_product_id=self._service("Newer Fallback").id,
            discount_product_id=self._service("Newer Discount").id,
        )
        first.discount_product_id = False

        store = self._store()
        self.assertEqual(store.fallback_product_id, first.fallback_product_id)
        self.assertEqual(store.discount_product_id, second.discount_product_id)
        self.assertEqual(store.shipping_product_id, first.shipping_product_id)
        self.assertFalse(self._alerts(store))

    def test_17_reuses_custom_product_from_an_earlier_active_store_in_batch(self):
        custom = self._service("Batch Custom Fallback")
        first, second = self.env["omni.store"].create([
            {"name": "Active Batch First", "state": "active", "fallback_product_id": custom.id},
            {"name": "Active Batch Second"},
        ])
        self.assertEqual(first.fallback_product_id, custom)
        self.assertEqual(second.fallback_product_id, custom)
        self.assertEqual(self._product_count(self.env, second.company_id), 2)
        self.assertFalse(self._alerts(second))

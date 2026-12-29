# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-locals,too-many-statements
"""Tests for omnichannel external mappings, mixin, concurrency, and security."""
import threading
from unittest.mock import patch
import psycopg2.errors

from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Command
from odoo.orm.registry import Registry
from odoo.tests.common import DummyRLock, tagged
from odoo.tools import mute_logger

from ..exceptions import OmniError, OmniNotMapped, OmniProductNotFound, RetryableJobError
from .common import OmniCase, create_store_without_default_products


@tagged("post_install", "-at_install")
class TestOmniMapping(OmniCase):
    """Test omni.external.mapping, omni.mapping.mixin, product finding, and concurrency."""

    def _run_competing_mapping_transaction(self, worker_func, cr_a, env_b, timeout=10):
        """Run worker_func in a background thread competing against cr_a and return result."""
        thread_result = {"exception": None, "query_ok": False}
        b_reached_create = threading.Event()
        mapping_cls = self.env["omni.external.mapping"].__class__
        orig_create = mapping_cls.create

        def wrapped_create(self_model, vals_list):
            if threading.current_thread() is thread:
                b_reached_create.set()
            return orig_create(self_model, vals_list)

        def target():
            try:
                with mute_logger("odoo.sql_db"):
                    worker_func()
            except Exception as ex:  # pylint: disable=broad-exception-caught
                thread_result["exception"] = ex
                try:
                    env_b.cr.execute("SELECT 1")
                    thread_result["query_ok"] = True
                except Exception:  # pylint: disable=broad-exception-caught
                    thread_result["query_ok"] = False

        with patch.object(mapping_cls, "create", wrapped_create):
            with patch.object(Registry, "_lock", DummyRLock()):
                thread = threading.Thread(target=target)
                thread.start()

                self.assertTrue(
                    b_reached_create.wait(timeout=timeout),
                    "Worker thread did not reach mapping creation",
                )
                cr_a.commit()
                thread.join(timeout=timeout)

        self.assertFalse(thread.is_alive(), "Worker thread timed out or hung on lock")
        return thread_result

    def test_01_create_find_and_to_external(self):
        """Mapping creation, lookup via _omni_from_external, and reverse lookup via _omni_to_external."""
        product = self.env["product.product"].create({
            "name": "Test Product 1",
            "default_code": "PROD_01",
        })
        mapping = product._omni_create_mapping(
            self.store,
            code="EXT_P1",
            name="External Product 1",
            reference="SKU_P1",
        )
        self.assertEqual(mapping.store_id, self.store)
        self.assertEqual(mapping.res_model, "product.product")
        self.assertEqual(mapping.res_id, product.id)
        self.assertEqual(mapping.code, "EXT_P1")
        self.assertEqual(mapping.name, "External Product 1")
        self.assertEqual(mapping.reference, "SKU_P1")

        # Reverse lookup to external code
        self.assertEqual(product._omni_to_external(self.store), "EXT_P1")

        # Unmapped record returns False
        unmapped_product = self.env["product.product"].create({"name": "Unmapped Product"})
        self.assertFalse(unmapped_product._omni_to_external(self.store))

        # Forward lookup from external code
        found_product = self.env["product.product"]._omni_from_external(self.store, "EXT_P1")
        self.assertEqual(found_product, product)

        # Lookup with unknown code without raise_error returns empty recordset
        not_found = self.env["product.product"]._omni_from_external(
            self.store, "NON_EXISTENT", raise_error=False
        )
        self.assertFalse(not_found)

        # Lookup with unknown code with raise_error raises OmniNotMapped
        with self.assertRaises(OmniNotMapped):
            self.env["product.product"]._omni_from_external(
                self.store, "NON_EXISTENT", raise_error=True
            )

        # Other standard models inheriting mixin: res.partner
        partner = self.env["res.partner"].create({"name": "External Customer"})
        part_map = partner._omni_create_mapping(self.store, code="CUST_EXT_01")
        self.assertEqual(part_map.res_model, "res.partner")
        self.assertEqual(partner._omni_to_external(self.store), "CUST_EXT_01")
        self.assertEqual(
            self.env["res.partner"]._omni_from_external(self.store, "CUST_EXT_01"),
            partner,
        )

    def test_02_upsert_does_not_duplicate(self):
        """Calling _omni_create_mapping again with same code updates existing mapping without duplicate."""
        product = self.env["product.product"].create({
            "name": "Upsert Product",
            "default_code": "UP_01",
        })
        map1 = product._omni_create_mapping(
            self.store,
            code="EXT_UP",
            name="Initial Name",
            reference="UP_SKU_1",
        )
        map2 = product._omni_create_mapping(
            self.store,
            code="EXT_UP",
            name="Updated Name",
            reference="UP_SKU_2",
        )
        self.assertEqual(map1.id, map2.id)
        self.assertEqual(map1.name, "Updated Name")
        self.assertEqual(map1.reference, "UP_SKU_2")

        count = self.env["omni.external.mapping"].search_count([
            ("store_id", "=", self.store.id),
            ("res_model", "=", "product.product"),
            ("res_id", "=", product.id),
        ])
        self.assertEqual(count, 1)

    def test_03_product_can_have_two_codes_but_external_code_is_unique(self):
        """TC-106-05: the same external code cannot be reassigned to another product."""
        product = self.env["product.product"].create({
            "name": "Single Code Product",
            "default_code": "SCP_01",
        })
        product._omni_create_mapping(self.store, code="CODE_A")

        second = product._omni_create_mapping(self.store, code="CODE_B")
        codes = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id), ("res_model", "=", "product.product"), ("res_id", "=", product.id),
        ], order="id").mapped("code")
        self.assertEqual(codes, ["CODE_A", "CODE_B"])
        self.assertEqual(product._omni_create_mapping(self.store, code="CODE_B"), second)

        # Also external code cannot be re-mapped to another record
        other_product = self.env["product.product"].create({
            "name": "Other Product",
            "default_code": "SCP_02",
        })
        with self.assertRaises(OmniError):
            other_product._omni_create_mapping(self.store, code="CODE_A")

    def test_04_sku_match_creates_mapping(self):
        """_omni_find_product matches by SKU when no mapping exists and automatically creates mapping."""
        product = self.env["product.product"].create({
            "name": "SKU Match Product",
            "default_code": "SKU_MATCH_100",
        })
        found = self.store._omni_find_product(code="EXT_FIND_100", sku="SKU_MATCH_100")
        self.assertEqual(found, product)

        # Mapping is created
        self.assertEqual(product._omni_to_external(self.store), "EXT_FIND_100")
        mapping = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("code", "=", "EXT_FIND_100"),
        ])
        self.assertEqual(mapping.reference, "SKU_MATCH_100")

        # Subsequent search finds product via mapping directly
        found_second = self.store._omni_find_product(code="EXT_FIND_100", sku=None)
        self.assertEqual(found_second, product)
        self.assertEqual(self.store._omni_find_product(code="EXT_FIND_SECOND", sku="SKU_MATCH_100"), product)
        codes = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id), ("res_model", "=", "product.product"), ("res_id", "=", product.id),
        ], order="id").mapped("code")
        self.assertEqual(codes, ["EXT_FIND_100", "EXT_FIND_SECOND"])

    def test_product_lookup_by_sku_leaves_external_code_unmapped(self):
        """SKU and mapped-code lookups both leave existing mapping state untouched."""
        product = self.env["product.product"].create({
            "name": "Read-only lookup fixture", "default_code": "FIXTURE-LOOKUP-SKU",
        })
        code = "FIXTURE-LOOKUP-EXTERNAL"
        self.assertEqual(self.store._omni_find_product_lookup(code, product.default_code), product)
        self.assertFalse(product._omni_to_external(self.store))
        self.assertIsNone(self.store._omni_find_product_lookup(code))
        mapping = product._omni_create_mapping(self.store, code=code, reference="FIXTURE-ORIGINAL-REFERENCE")
        self.assertEqual(self.store._omni_find_product_lookup(code, "FIXTURE-DIFFERENT-SKU"), product)
        self.assertEqual(mapping.reference, "FIXTURE-ORIGINAL-REFERENCE")

    def test_05_duplicate_sku_two_products_does_not_match(self):
        """TC-106-06: an ambiguous SKU resolves to no product and creates no mapping."""
        self.env["product.product"].create({
            "name": "Prod Dup A",
            "default_code": "98144",
        })
        self.env["product.product"].create({
            "name": "Prod Dup B",
            "default_code": "98144",
        })
        found = self.store._omni_find_product(code="EXT_DUP_X", sku="98144")
        self.assertIsNone(found)

        mapping = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("code", "=", "EXT_DUP_X"),
        ])
        self.assertFalse(mapping)

    def test_06_sku_owned_by_another_product_raises_omni_product_not_found(self):
        """A reference can repeat across listings only when they point to the same variant."""
        tmpl = self.env["product.template"].create({"name": "Other Listing Tmpl"})
        ext_tmpl = tmpl._omni_create_mapping(self.store, code="7777", name="Other listing")
        var = tmpl.product_variant_id
        var._omni_create_mapping(
            self.store,
            code="7777-1",
            name="Other model",
            reference="HELMET-BLACK-XL",
            parent=ext_tmpl,
        )

        other = self.env["product.product"].create({"name": "Different physical product"})
        with self.assertRaises(OmniProductNotFound) as cm:
            other._omni_create_mapping(self.store, code="3001-1", reference="HELMET-BLACK-XL")
        message = str(cm.exception)
        self.assertIn("HELMET-BLACK-XL", message)
        self.assertIn("another external listing", message)
        self.assertNotIn("Shopee", message)
        self.assertNotIn("\n", message)

        other_parent = tmpl._omni_create_mapping(self.store, code="3001", reference="HELMET-BLACK-XL")
        alias = var._omni_create_mapping(self.store, code="3001-1", reference="HELMET-BLACK-XL", parent=other_parent)
        self.assertEqual(alias.res_id, var.id)
        self.assertEqual(alias.parent_id, other_parent)

    @mute_logger("odoo.sql_db")
    def test_non_product_models_still_have_one_mapping_per_record(self):
        """The partial index rejects duplicate mappings for non-product resources."""
        mapping_model = self.env["omni.external.mapping"]
        for model in ("sale.order", "stock.location", "product.attribute", "product.attribute.value"):
            with self.subTest(model=model):
                vals = {"store_id": self.store.id, "res_model": model, "res_id": 990, "code": "FIRST"}
                mapping_model.create(vals)
                with self.assertRaises(psycopg2.errors.UniqueViolation) as error, self.env.cr.savepoint():
                    mapping_model.create(dict(vals, code="SECOND"))
                self.assertEqual(error.exception.diag.constraint_name, "omni_external_mapping_res_uniq")

    def test_reference_conflict_message_channel_neutral_in_core(self):
        """F5: omni_core default conflict message is channel-neutral and does not mention Shopee."""
        msg = self.store._omni_reference_conflict_message("product.product", "SKU-TEST-123", 123)
        self.assertIn("SKU-TEST-123", msg)
        self.assertIn("another external listing", msg)
        self.assertNotIn("Shopee", msg)

    def test_orphaned_mapping_rebinds_to_new_record(self):
        """When the target record of an external mapping was deleted, re-mapping the code rebinds res_id."""
        old_partner = self.env["res.partner"].create({"name": "Deleted Buyer"})
        mapping = old_partner._omni_create_mapping(self.store, code="ORPHAN_BUYER_01", name="Deleted Buyer")
        old_id = old_partner.id
        old_partner.unlink()
        self.assertFalse(self.env["res.partner"].browse(old_id).exists())

        new_partner = self.env["res.partner"].create({"name": "Recreated Buyer"})
        rebound = new_partner._omni_create_mapping(self.store, code="ORPHAN_BUYER_01", name="Recreated Buyer")
        self.assertEqual(rebound.id, mapping.id)
        self.assertEqual(rebound.res_id, new_partner.id)
        self.assertEqual(rebound.name, "Recreated Buyer")

    def test_staff_cannot_repoint_existing_mapping(self):
        """Staff match new codes, but cannot change what an existing code points to."""
        right, wrong = self.env["product.product"].create([{"name": "Right item"}, {"name": "Wrong item"}])
        parent = self.env["omni.external.mapping"].create({
            "store_id": self.store.id, "res_model": "product.template", "res_id": right.product_tmpl_id.id,
            "code": "REPOINT-T",
        })
        other_store = create_store_without_default_products(self.env, {
            "name": "Other Store", "channel": "none", "company_id": self.company.id,
        })
        mapping = right.with_user(self.user_a)._omni_create_mapping(
            self.store.with_user(self.user_a), code="REPOINT-1", name="Right item")
        self.assertEqual(mapping.create_uid, self.user_a)
        self.env.flush_all()
        for vals in (
            {"res_id": wrong.id},
            {"res_model": "res.partner"},
            {"code": "REPOINT-2"},
            {"store_id": other_store.id},
            {"parent_id": parent.id},
            {"reference": "OTHER-SKU"},
        ):
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.env.cr.savepoint():
                mapping.write(vals)
        self.assertEqual(mapping.res_id, right.id)

        # Importing the listing again still refreshes the label, SKU and parent.
        right.with_user(self.user_a)._omni_create_mapping(
            self.store.with_user(self.user_a), code="REPOINT-1", name="Renamed", reference="NEW-SKU",
            parent=parent.with_user(self.user_a))
        self.assertEqual((mapping.name, mapping.reference, mapping.parent_id), ("Renamed", "NEW-SKU", parent))

    def test_mapping_change_is_logged_on_store(self):
        """A repointed mapping leaves who, which code, and the old and new target on the store."""
        old, new = self.env["product.product"].create([{"name": "Old item"}, {"name": "New item"}])
        mapping = old._omni_create_mapping(self.store, code="AUDIT-1", name="Old item")
        before = self.store.message_ids
        mapping.with_user(self.manager_a).write({"name": "Label only"})
        self.assertEqual(self.store.message_ids, before)
        mapping.with_user(self.manager_a).write({"res_id": new.id})
        note = self.store.message_ids - before
        self.assertEqual(len(note), 1)
        self.assertEqual(note.author_id, self.manager_a.partner_id)
        for text in ("AUDIT-1", "product.product", str(old.id), str(new.id)):
            self.assertIn(text, note.body)

        # A job run by staff that rebinds the code of a deleted record is recorded too.
        partner, recreated = self.env["res.partner"].create([{"name": "Deleted"}, {"name": "Recreated"}])
        partner._omni_create_mapping(self.store, code="AUDIT-2")
        partner.unlink()
        before = self.store.message_ids
        recreated.with_user(self.user_a)._omni_create_mapping(self.store.with_user(self.user_a), code="AUDIT-2")
        note = self.store.message_ids - before
        self.assertEqual((len(note), note.author_id), (1, self.user_a.partner_id))

    def test_07_concurrent_mapping_race_converts_to_retryable_job_error(self):
        """Two concurrent transactions creating the same external code on same store raise UniqueViolation,
        which is converted to RetryableJobError inside a job, or OmniError outside a job."""
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store_rec = create_store_without_default_products(setup_env, {
            "name": "Store Mapping Race Test",
            "channel": "none",
            "company_id": self.company.id,
        })
        prod_a_rec = setup_env["product.product"].create({"name": "Prod Race A"})
        prod_b_rec = setup_env["product.product"].create({"name": "Prod Race B"})
        setup_cr.commit()
        store_id = store_rec.id
        prod_a_id = prod_a_rec.id
        prod_b_id = prod_b_rec.id

        def cleanup_committed():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_env["omni.external.mapping"].search([("store_id", "=", store_id)]).unlink()
            clean_env["product.product"].browse([prod_a_id, prod_b_id]).unlink()
            clean_env["omni.store"].browse(store_id).unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_committed)

        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)

        env_a = self.env(cr=cr_a)
        env_b = self.env(cr=cr_b)
        store_a = env_a["omni.store"].browse(store_id)
        store_b = env_b["omni.store"].browse(store_id)
        prod_a = env_a["product.product"].browse(prod_a_id)
        prod_b = env_b["product.product"].browse(prod_b_id)

        # 1. Cursor A creates mapping and flushes, but does not commit
        map_a = prod_a._omni_create_mapping(store_a, code="RACE_MAP_01")
        self.assertTrue(map_a)
        env_a.flush_all()

        # 2. Worker B runs in a thread inside a job (context has job_uuid)
        def worker_b():
            prod_b.with_context(job_uuid="test_job_race_uuid")._omni_create_mapping(
                store_b, code="RACE_MAP_01"
            )

        thread_result = self._run_competing_mapping_transaction(worker_b, cr_a, env_b)
        self.assertIsInstance(
            thread_result["exception"],
            RetryableJobError,
            f"Expected RetryableJobError, got {thread_result['exception']!r}",
        )
        self.assertTrue(thread_result["query_ok"], "Transaction B should remain usable")

        # Outside a job (no job_uuid), UniqueViolation converts to OmniError
        mapping_cls = self.env["omni.external.mapping"].__class__

        class CodeUniqueViolation(psycopg2.errors.UniqueViolation):
            """Simulated UniqueViolation for code unique index."""

            @property
            def diag(self):
                """Simulated diagnostics with code constraint name."""
                return type("Diag", (), {"constraint_name": "omni_external_mapping_code_uniq"})()

        with patch.object(mapping_cls, "create", side_effect=CodeUniqueViolation("code uniq")):
            with self.assertRaises(OmniError):
                self.env["product.product"].create({"name": "P_Err"})._omni_create_mapping(
                    self.store, code="CODE_OUTSIDE_JOB"
                )

        # Unrelated constraint re-raises raw exception
        class OtherUniqueViolation(psycopg2.errors.UniqueViolation):
            """Simulated UniqueViolation for other constraint."""

            @property
            def diag(self):
                """Simulated diagnostics with unrelated constraint name."""
                return type("Diag", (), {"constraint_name": "other_unrelated_uniq"})()

        with patch.object(mapping_cls, "create", side_effect=OtherUniqueViolation("other")):
            with self.assertRaises(psycopg2.errors.UniqueViolation):
                self.env["product.product"].create({"name": "P_Err2"})._omni_create_mapping(
                    self.store, code="CODE_OTHER"
                )

    def test_08_variant_mappings_without_sku_coexist(self):
        """Multiple variant mappings without SKU ('' and False) can coexist on the same store."""
        prod1 = self.env["product.product"].create({"name": "No SKU Variant 1"})
        prod2 = self.env["product.product"].create({"name": "No SKU Variant 2"})
        prod3 = self.env["product.product"].create({"name": "No SKU Variant 3"})

        map1 = prod1._omni_create_mapping(self.store, code="VAR_NO_SKU_1", reference="")
        map2 = prod2._omni_create_mapping(self.store, code="VAR_NO_SKU_2", reference=False)
        map3 = prod3._omni_create_mapping(self.store, code="VAR_NO_SKU_3", reference="   ")

        self.assertFalse(map1.reference)
        self.assertFalse(map2.reference)
        self.assertFalse(map3.reference)

        # All three mappings exist and are separate
        mappings = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("code", "in", ["VAR_NO_SKU_1", "VAR_NO_SKU_2", "VAR_NO_SKU_3"]),
        ])
        self.assertEqual(len(mappings), 3)

    def test_09_concurrent_new_sku_two_listings_retry_then_conflict(self):
        """Two concurrent transactions creating two listings with different codes but same new SKU:
        second transaction gets RetryableJobError, on retry raises OmniProductNotFound,
        and only one mapping exists in DB."""
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store_rec = create_store_without_default_products(setup_env, {
            "name": "Store SKU Race Test",
            "channel": "none",
            "company_id": self.company.id,
        })
        tmpl_a_rec = setup_env["product.template"].create({"name": "Listing A Tmpl"})
        var_a_rec = tmpl_a_rec.product_variant_id
        tmpl_b_rec = setup_env["product.template"].create({"name": "Listing B Tmpl"})
        var_b_rec = tmpl_b_rec.product_variant_id
        setup_cr.commit()
        store_id = store_rec.id
        var_a_id = var_a_rec.id
        var_b_id = var_b_rec.id

        def cleanup_committed():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_env["omni.external.mapping"].search([("store_id", "=", store_id)]).unlink()
            clean_env["product.template"].browse([tmpl_a_rec.id, tmpl_b_rec.id]).unlink()
            clean_env["omni.store"].browse(store_id).unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_committed)

        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)

        env_a = self.env(cr=cr_a)
        env_b = self.env(cr=cr_b)
        store_a = env_a["omni.store"].browse(store_id)
        store_b = env_b["omni.store"].browse(store_id)
        var_a = env_a["product.product"].browse(var_a_id)
        var_b = env_b["product.product"].browse(var_b_id)

        parent_a = env_a["omni.external.mapping"].create({
            "store_id": store_id,
            "res_model": "product.template",
            "res_id": tmpl_a_rec.id,
            "code": "LISTING_A_CODE",
            "name": "Listing A",
        })
        parent_b = env_b["omni.external.mapping"].create({
            "store_id": store_id,
            "res_model": "product.template",
            "res_id": tmpl_b_rec.id,
            "code": "LISTING_B_CODE",
            "name": "Listing B",
        })

        # 1. Transaction A creates variant mapping with shared SKU and flushes, does not commit
        map_a = var_a._omni_create_mapping(
            store_a,
            code="VAR_A_CODE",
            name="Var A",
            reference="NEW_SHARED_SKU",
            parent=parent_a,
        )
        self.assertTrue(map_a)
        env_a.flush_all()

        # 2. Worker B runs in a thread inside a job (context has job_uuid)
        def worker_b():
            var_b.with_context(job_uuid="test_job_sku_race_uuid")._omni_create_mapping(
                store_b,
                code="VAR_B_CODE",
                name="Var B",
                reference="NEW_SHARED_SKU",
                parent=parent_b,
            )

        thread_result = self._run_competing_mapping_transaction(worker_b, cr_a, env_b)
        self.assertIsInstance(
            thread_result["exception"],
            RetryableJobError,
            f"Expected RetryableJobError on concurrent SKU claim, got {thread_result['exception']!r}",
        )
        self.assertTrue(thread_result["query_ok"], "Transaction B should remain usable")

        # 3. Retrying the step: Transaction B rolls back failed job transaction,
        # then checks reference conflict against committed DB state.
        # Since listing A has committed NEW_SHARED_SKU under LISTING_A_CODE, listing B (LISTING_B_CODE)
        # sees the conflict and raises OmniProductNotFound
        cr_b.rollback()
        retry_store = env_b["omni.store"].browse(store_id)
        with self.assertRaises(OmniProductNotFound) as cm:
            var_b._omni_create_mapping(retry_store, code="VAR_B_CODE", reference="NEW_SHARED_SKU")
        self.assertIn("NEW_SHARED_SKU", str(cm.exception))
        self.assertIn("another external listing", str(cm.exception))
        self.assertNotIn("Shopee", str(cm.exception))

        # Only one mapping exists for that SKU in DB
        sku_mappings = env_b["omni.external.mapping"].search([
            ("store_id", "=", store_id),
            ("reference", "=", "NEW_SHARED_SKU"),
        ])
        self.assertEqual(len(sku_mappings), 1)
        self.assertEqual(sku_mappings.code, "VAR_A_CODE")

    def test_10_company_isolation(self):
        """Cross-company access is blocked for omni.external.mapping."""
        product = self.env["product.product"].create({"name": "Company Isolated Product"})
        mapping = product._omni_create_mapping(self.store, code="ISO_MAP_01")
        self.assert_company_isolated(mapping)

    def test_11_company_consistency_product_lookup_and_mapping(self):
        """User with companies A and B allowed:
        - Product in company B cannot be found or mapped for store in company A.
        - Direct mapping of company B product to store in company A raises ValidationError.
        - Shared (no company) product can be found and mapped fine."""
        multi_user = self.env["res.users"].create({
            "name": "Multi Company Mapping User",
            "login": "multi_map_user",
            "email": "multi_map_user@example.com",
            "company_id": self.company.id,
            "company_ids": [Command.set([self.company.id, self.company_b.id])],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("omni_core.group_omni_user").id,
            ])],
        })
        multi_env = self.env(
            user=multi_user,
            context=dict(self.env.context, allowed_company_ids=[self.company.id, self.company_b.id]),
        )
        store_a = self.store.with_env(multi_env)

        # Product in company B
        prod_b = self.env["product.product"].create({
            "name": "Product in Comp B",
            "default_code": "SKU_COMP_B_ONLY",
            "company_id": self.company_b.id,
        })
        self.assertEqual(prod_b.company_id, self.company_b)

        # 1. Lookup for store in company A cannot match prod_b
        found = store_a._omni_find_product(code="EXT_B_ONLY", sku="SKU_COMP_B_ONLY")
        self.assertIsNone(found)
        no_map = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("code", "=", "EXT_B_ONLY"),
        ])
        self.assertFalse(no_map)

        # 2. Creating a mapping of store A to company-B product raises ValidationError
        with self.assertRaises(ValidationError):
            prod_b._omni_create_mapping(self.store, code="EXT_B_DIRECT")

        with self.assertRaises(ValidationError):
            self.env["omni.external.mapping"].create({
                "store_id": self.store.id,
                "res_model": "product.product",
                "res_id": prod_b.id,
                "code": "EXT_B_DIRECT_RAW",
            })

        # 3. Shared product (company_id=False) maps fine
        prod_shared = self.env["product.product"].create({
            "name": "Shared Product",
            "default_code": "SKU_SHARED_PROD",
            "company_id": False,
        })
        self.assertFalse(prod_shared.company_id)
        found_shared = store_a._omni_find_product(code="EXT_SHARED", sku="SKU_SHARED_PROD")
        self.assertEqual(found_shared, prod_shared)
        shared_map = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("code", "=", "EXT_SHARED"),
        ])
        self.assertTrue(shared_map)
        self.assertEqual(shared_map.res_id, prod_shared.id)

    def test_12_exact_sku_matching_without_trimming(self):
        """Looking up a SKU compares default_code exactly without stripping spaces."""
        prod1 = self.env["product.product"].create({
            "name": "Product Exact 1",
            "default_code": "SKU_A",
        })
        prod2 = self.env["product.product"].create({
            "name": "Product Exact 2",
            "default_code": " SKU_A ",
        })

        # Lookup with ' SKU_A ' matches only prod2
        found = self.store._omni_find_product(code="EXT_EXACT_SPACES", sku=" SKU_A ")
        self.assertEqual(found, prod2)
        mapping = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("code", "=", "EXT_EXACT_SPACES"),
        ])
        self.assertEqual(mapping.reference, " SKU_A ")

        # Lookup with 'SKU_A' matches only prod1
        found1 = self.store._omni_find_product(code="EXT_EXACT_PLAIN", sku="SKU_A")
        self.assertEqual(found1, prod1)

    def test_13_parent_mapping_validation(self):
        """Parent of _omni_create_mapping must be an omni.external.mapping record of same store,
        and for product.product it must map a product.template."""
        tmpl = self.env["product.template"].create({"name": "Parent Test Tmpl"})
        tmpl_map = tmpl._omni_create_mapping(self.store, code="TMPL_MAP_10")
        var = tmpl.product_variant_id

        # 1. Invalid parent type (string, int) raises ValidationError
        with self.assertRaises(ValidationError):
            var._omni_create_mapping(self.store, code="VAR_ERR_1", parent="TMPL_MAP_10")
        with self.assertRaises(ValidationError):
            var._omni_create_mapping(self.store, code="VAR_ERR_2", parent=123)

        # 2. Parent mapping belonging to a different store raises ValidationError
        other_store = self.env["omni.store"].create({
            "name": "Other Store For Parent",
            "channel": "none",
            "company_id": self.company.id,
        })
        other_tmpl_map = tmpl._omni_create_mapping(other_store, code="OTHER_TMPL_MAP")
        with self.assertRaises(ValidationError):
            var._omni_create_mapping(self.store, code="VAR_ERR_STORE", parent=other_tmpl_map)

        # 3. Parent mapping for product.product must map product.template (not partner)
        partner = self.env["res.partner"].create({"name": "Not A Template"})
        partner_map = partner._omni_create_mapping(self.store, code="PARTNER_AS_PARENT")
        with self.assertRaises(ValidationError):
            var._omni_create_mapping(self.store, code="VAR_ERR_MODEL", parent=partner_map)

        # 4. Valid parent maps successfully
        valid_map = var._omni_create_mapping(self.store, code="VAR_VALID", parent=tmpl_map)
        self.assertEqual(valid_map.parent_id, tmpl_map)

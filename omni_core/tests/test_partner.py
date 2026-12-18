# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code
"""Tests for customer resolution, partner mapping, masked data, and concurrency."""
from unittest.mock import MagicMock, patch
import psycopg2.errors

from odoo.fields import Command
from odoo.tests.common import tagged

from ..exceptions import OmniError, RetryableJobError
from .common import OmniCase


@tagged("post_install", "-at_install")
class TestOmniPartner(OmniCase):
    """Test res.partner creation, deduplication by buyer code, and masked fields."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product = cls.env["product.product"].create({
            "name": "Test Partner Product",
            "default_code": "SKU-PARTNER-PROD",
            "type": "consu",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.store.write({
            "fallback_product_id": cls.product.id,
        })

    def test_01_masked_data_not_written(self):
        """Masked data (None or asterisks) is never written to res.partner."""
        contract = {
            "id": "ORD_MASKED_01",
            "ref": "ORD_MASKED_01",
            "amount_total": 50.0,
            "customer": {
                "id": "buyer_masked_101",
                "name": "Ngu*** ***",
                "phone": "+8490****123",
                "street": "****",
                "street2": "****",
                "city": "Da Nang",
                "email": None,
                "country_code": "VN",
            },
            "lines": [
                {
                    "id": "l_mask",
                    "sku": "SKU-PARTNER-PROD",
                    "qty": 1.0,
                    "price_unit": 50.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        partner = record.order_id.partner_id
        self.assertTrue(partner)

        # Name must not contain asterisks (fallback to buyer ID if masked)
        self.assertNotIn("*", partner.name)
        self.assertFalse(partner.phone)
        self.assertFalse(partner.street)
        self.assertFalse(partner.street2)
        self.assertFalse(partner.email)
        self.assertEqual(partner.city, "Da Nang")

    def test_02_unfamiliar_province_leaves_state_empty(self):
        """Unrecognized province / state does not raise an error; partner state_id is left empty."""
        contract = {
            "id": "ORD_STRANGE_STATE_01",
            "ref": "ORD_STRANGE_STATE_01",
            "amount_total": 50.0,
            "customer": {
                "id": "buyer_strange_state",
                "name": "Buyer Strange State",
                "city": "Unknown City",
                "state": "NonExistentProvince999",
                "country_code": "VN",
            },
            "lines": [
                {
                    "id": "l_state",
                    "sku": "SKU-PARTNER-PROD",
                    "qty": 1.0,
                    "price_unit": 50.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        partner = record.order_id.partner_id
        self.assertTrue(partner)
        self.assertFalse(partner.state_id)
        self.assertEqual(partner.name, "Buyer Strange State")

    def test_03_two_orders_same_buyer_share_one_partner(self):
        """Two orders for the same buyer code resolve to the same res.partner record."""
        buyer_info = {
            "id": "buyer_shared_999",
            "name": "Repeat Shopee Customer",
            "city": "Hanoi",
            "country_code": "VN",
        }
        order_1_raw = {
            "id": "ORD_REPEAT_01",
            "ref": "ORD_REPEAT_01",
            "amount_total": 50.0,
            "customer": dict(buyer_info),
            "lines": [{
                "id": "line_01",
                "product_code": "PCODE_PARTNER_PROD",
                "sku": "SKU-PARTNER-PROD",
                "qty": 1.0,
                "price_unit": 50.0,
            }],
        }
        order_2_raw = {
            "id": "ORD_REPEAT_02",
            "ref": "ORD_REPEAT_02",
            "amount_total": 50.0,
            "customer": dict(buyer_info),
            "lines": [{
                "id": "line_02",
                "product_code": "PCODE_PARTNER_PROD",
                "sku": "SKU-PARTNER-PROD",
                "qty": 1.0,
                "price_unit": 50.0,
            }],
        }

        self.fake_adapter.orders = [order_1_raw, order_2_raw]
        rec1 = self.store._omni_create_input_record(order_1_raw)
        rec2 = self.store._omni_create_input_record(order_2_raw)

        self.perform_jobs()

        self.assertEqual(rec1.state, "done")
        self.assertEqual(rec2.state, "done")

        self.assertTrue(rec1.order_id.partner_id)
        self.assertTrue(rec2.order_id.partner_id)
        self.assertEqual(rec1.order_id.partner_id, rec2.order_id.partner_id)

        # Mapping count for this buyer code on this store must be exactly 1
        mappings = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("res_model", "=", "res.partner"),
            ("code", "=", "buyer_shared_999"),
        ])
        self.assertEqual(len(mappings), 1)
        self.assertEqual(mappings.res_id, rec1.order_id.partner_id.id)

    def test_04_concurrent_buyer_creation_converts_to_retryable_job_error(self):
        """Concurrent mapping conflict on buyer external code converts to RetryableJobError."""
        class CodeUniqueViolation(psycopg2.errors.UniqueViolation):
            """Simulated UniqueViolation for mapping code index."""

            @property
            def diag(self):
                """Simulated diagnostic info for unique violation."""
                diag = MagicMock()
                diag.constraint_name = "omni_external_mapping_code_uniq"
                return diag

        contract = {
            "id": "ORD_RACE_BUYER_01",
            "ref": "ORD_RACE_BUYER_01",
            "amount_total": 50.0,
            "customer": {"id": "BUYER_RACE_01", "name": "Buyer Race Partner"},
            "lines": [{"id": "l1", "sku": "SKU-PARTNER-PROD", "qty": 1.0, "price_unit": 50.0}],
        }
        self.fake_adapter.orders = [contract]
        self.store._omni_create_input_record(contract)

        with patch.object(type(self.env["omni.external.mapping"]), "create", side_effect=CodeUniqueViolation):
            with self.assertRaises(RetryableJobError):
                self.perform_jobs()

    def test_05_separate_shipping_and_billing_contacts(self):
        """Distinct shipping and billing contacts are created as children of customer partner."""
        contract = {
            "id": "ORD_CONTACTS_01",
            "ref": "ORD_CONTACTS_01",
            "amount_total": 50.0,
            "customer": {
                "id": "buyer_parent_01",
                "name": "Parent Customer",
                "city": "Hanoi",
            },
            "shipping": {
                "name": "Shipping Recipient",
                "street": "100 Delivery Rd",
                "city": "Hai Phong",
            },
            "billing": {
                "name": "Invoice Entity",
                "street": "200 Billing Rd",
                "city": "Hanoi",
            },
            "lines": [{"id": "l1", "sku": "SKU-PARTNER-PROD", "qty": 1.0, "price_unit": 50.0}],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        order = record.order_id
        parent_partner = order.partner_id
        self.assertEqual(parent_partner.name, "Parent Customer")

        shipping_partner = order.partner_shipping_id
        self.assertNotEqual(shipping_partner, parent_partner)
        self.assertEqual(shipping_partner.parent_id, parent_partner)
        self.assertEqual(shipping_partner.type, "delivery")
        self.assertEqual(shipping_partner.name, "Shipping Recipient")

        invoice_partner = order.partner_invoice_id
        self.assertNotEqual(invoice_partner, parent_partner)
        self.assertEqual(invoice_partner.parent_id, parent_partner)
        self.assertEqual(invoice_partner.type, "invoice")
        self.assertEqual(invoice_partner.name, "Invoice Entity")

    def test_06_equal_shipping_and_billing_shares_delivery_partner(self):
        """When billing equals shipping (and differs from customer), invoice contact uses shipping partner."""
        address_info = {
            "name": "Same Recipient",
            "street": "123 Shared Delivery St",
            "city": "Da Nang",
            "country_code": "VN",
        }
        contract = {
            "id": "ORD_EQUAL_SHIP_BILL_01",
            "ref": "ORD_EQUAL_SHIP_BILL_01",
            "amount_total": 50.0,
            "customer": {
                "id": "buyer_shared_addr_01",
                "name": "Buyer Person",
                "city": "Hanoi",
            },
            "shipping": dict(address_info),
            "billing": dict(address_info),
            "lines": [{"id": "l1", "sku": "SKU-PARTNER-PROD", "qty": 1.0, "price_unit": 50.0}],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        order = record.order_id
        self.assertNotEqual(order.partner_shipping_id, order.partner_id)
        self.assertEqual(order.partner_invoice_id, order.partner_shipping_id)
        self.assertEqual(order.partner_shipping_id.type, "delivery")
        self.assertEqual(order.partner_shipping_id.name, "Same Recipient")

    def test_07_direct_call_without_job_context_does_not_convert_to_retryable(self):
        """Direct call on record with stored job_uuid but no job context raises OmniError, not RetryableJobError."""
        class CodeUniqueViolation(psycopg2.errors.UniqueViolation):
            """Simulated UniqueViolation for mapping code index."""

            @property
            def diag(self):
                """Simulated diagnostic info for unique violation."""
                diag = MagicMock()
                diag.constraint_name = "omni_external_mapping_code_uniq"
                return diag

        contract = {
            "id": "ORD_DIRECT_NO_CTX_01",
            "ref": "ORD_DIRECT_NO_CTX_01",
            "amount_total": 50.0,
            "customer": {"id": "BUYER_DIRECT_01", "name": "Buyer Direct"},
            "lines": [{"id": "l1", "sku": "SKU-PARTNER-PROD", "qty": 1.0, "price_unit": 50.0}],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.assertTrue(record.job_uuid)

        # Clear any pending queue job so perform_jobs won't run it
        self.env["queue.job"].search([("uuid", "=", record.job_uuid)]).unlink()

        # Direct call without job_uuid in env.context
        self.assertNotIn("job_uuid", self.env.context)
        with patch.object(type(self.env["omni.external.mapping"]), "create", side_effect=CodeUniqueViolation):
            with self.assertRaises(OmniError) as cm:
                self.store._omni_create_order_from_input(record)
            self.assertNotIsInstance(cm.exception, RetryableJobError)

    def test_08_identical_delivery_address_reuses_child_contact_and_changed_creates_new(self):
        """Repeated orders to the same shipping address reuse the delivery child; a new address creates a new child."""
        parent = self.env["res.partner"].create({"name": "Repeat Buyer", "company_id": self.company.id})
        addr_a = {"name": "Recipient A", "phone": "0901234567", "street": "10 Main St", "city": "Hanoi"}
        addr_b = {"name": "Recipient A", "phone": "0901234567", "street": "20 Other St", "city": "Hanoi"}
        first = self.env["res.partner"]._omni_find_or_create_partner(
            self.store, addr_a, parent_partner=parent, contact_type="delivery",
        )
        second = self.env["res.partner"]._omni_find_or_create_partner(
            self.store, addr_a, parent_partner=parent, contact_type="delivery",
        )
        third = self.env["res.partner"]._omni_find_or_create_partner(
            self.store, addr_b, parent_partner=parent, contact_type="delivery",
        )
        self.assertEqual(first, second)
        self.assertNotEqual(first, third)
        self.assertEqual(third.parent_id, parent)

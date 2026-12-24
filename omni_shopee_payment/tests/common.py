# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,invalid-name,too-many-instance-attributes
"""Shared payment fixtures without a localization or marketplace connection."""
import copy
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

from odoo import fields
from odoo.fields import Command
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient  # pylint: disable=import-error,no-name-in-module
from odoo.addons.omni_shopee_return.tests.common import ReturnCase  # pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from .escrow_fixtures import ESCROW_FIXTURES

RELEASE_TS = 1790916131


@tagged("post_install", "-at_install")
class ShopeePaymentCase(ReturnCase):
    """Reuse stock/account fixtures once per class; scenarios add only their own data."""

    @classmethod
    def setUpClass(cls):
        """Configure one wallet and two accounting users without Omnichannel access."""
        super().setUpClass()
        cls.clearing = cls._make_account("SPCLR1", "Shopee clearing", "liability_payable", reconcile=True)
        cls.adjust = cls._make_account("SPADJ1", "Shopee adjustment", "expense")
        cls.outstanding = cls._make_account("SPOUT1", "Shopee outstanding", "asset_current", reconcile=True)
        cls.wallet = cls.env["account.journal"].create({
            "name": "Shopee wallet", "type": "bank", "code": "SPW1", "company_id": cls.company.id,
        })
        (cls.wallet.inbound_payment_method_line_ids | cls.wallet.outbound_payment_method_line_ids).write({
            "payment_account_id": cls.outstanding.id,
        })
        cls.shopee_partner = cls.env["res.partner"].create({"name": "Shopee", "is_company": True})
        cls.vnd = cls.env.ref("base.VND")
        cls.vnd.active = True
        if cls.vnd != cls.company.currency_id:
            cls.env["res.currency.rate"].create({
                "currency_id": cls.vnd.id, "name": "2026-01-01", "rate": 25000,
                "company_id": cls.company.id,
            })
        cls.company_pricelist = cls.env["product.pricelist"].create({
            "name": "Payment company currency", "currency_id": cls.company.currency_id.id,
            "company_id": cls.company.id,
        })
        cls.shopee_store.write({
            "shop_tz": "Asia/Ho_Chi_Minh", "shopee_escrow_start_date": "2026-09-01",
            "shopee_wallet_journal_id": cls.wallet.id,
            "shopee_vendor_partner_id": cls.shopee_partner.id,
            "shopee_fee_clearing_account_id": cls.clearing.id, "shopee_adjustment_account_id": cls.adjust.id,
            "shopee_escrow_sync_enabled": True,
        })
        cls.product = cls.env["product.product"].create({
            "name": "Shopee payment item", "type": "service", "invoice_policy": "order",
            "taxes_id": [Command.clear()], "categ_id": cls.category.id,
        })
        cls.accountant = new_test_user(
            cls.env, login="sp_accountant", groups="account.group_account_user",
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.manager = new_test_user(
            cls.env, login="sp_acc_manager", groups="account.group_account_manager",
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.foreign_store = cls.env["omni.store"].create({
            "name": "Other payment store", "channel": "shopee", "company_id": cls.company_b.id,
            "shopee_shop_id": "payment-b",
        })

    def setUp(self):
        """Fail loudly for any unmocked Shopee request, including swallowed errors."""
        super().setUp()
        self.fake_adapter_patcher.stop()
        self.unmocked_shopee_calls = []

        def refuse(_client, operation, *_args, **_kwargs):
            self.unmocked_shopee_calls.append(operation)
            raise AssertionError(f"unmocked Shopee API call: {operation}")

        self.startPatcher(patch.object(ShopeeAPIClient, "_shopee_request_once", autospec=True, side_effect=refuse))
        self.addCleanup(lambda: self.assertFalse(self.unmocked_shopee_calls, "unmocked Shopee API call"))

    @contextmanager
    def mock_shopee(self, order_sn, detail=None, shopee_currency=None):
        """Mock only escrow/order reads; preserve the real payment flow."""
        detail = detail if detail is not None else self.fixture(order_sn)
        currency = shopee_currency or self.company.currency_id.name
        with patch.object(ShopeeAPIClient, "get_escrow_detail_full", return_value=detail), patch.object(
                ShopeeAPIClient, "get_order_detail", return_value={"order_sn": order_sn, "currency": currency}):
            yield

    @staticmethod
    def synthetic_return_sn(return_sn):
        """Keep source examples separate from production return identifiers."""
        return f"TEST-{return_sn}"

    def fixture(self, order_sn):
        """Copy source numeric fixtures without mutating them."""
        detail = copy.deepcopy(ESCROW_FIXTURES[order_sn])
        detail["return_order_sn_list"] = [self.synthetic_return_sn(sn) for sn in detail["return_order_sn_list"]]
        return detail

    def fixture_return_sn(self, order_sn):
        """Return the synthetic return identifier listed by the escrow."""
        return self.fixture(order_sn)["return_order_sn_list"][0]

    def invoice_amount(self, order_sn):
        """Preserve the parser's invoice identity from the source."""
        income = ESCROW_FIXTURES[order_sn]["order_income"]
        base = income.get("original_cost_of_goods_sold") or income.get("cost_of_goods_sold") or 0
        return base - (income.get("voucher_from_seller") or 0) + (income.get("buyer_paid_shipping_fee") or 0)

    def make_order(self, order_sn, amount, product=None, pricelist=None):
        """Confirm a sale and map its marketplace identifier using the existing mapping API."""
        product = product or self.product
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id, "company_id": self.company.id,
            "warehouse_id": self.warehouse.id, "omni_store_id": self.shopee_store.id,
            "pricelist_id": (pricelist or self.company_pricelist).id,
            "order_line": [Command.create({
                "product_id": product.id, "product_uom_qty": 1, "price_unit": amount,
                "tax_ids": [Command.clear()],
            })],
        })
        order.action_confirm()
        if product.type == "service":
            order.order_line.qty_delivered = 1
        order._omni_create_mapping(self.shopee_store, order_sn)
        return order

    def invoice(self, order):
        """Post a real invoice with the shared journal."""
        move = order._create_invoices()
        move.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        move.action_post()
        return move

    def make_return(self, origin, return_sn, status="REFUND_PAID", confirm=True):
        """Build a return through the slice 2 negative-line foundation."""
        order = super().make_return(origin, {line: line.product_uom_qty for line in origin.order_line}, confirm=False)
        order.write({
            "omni_shopee_return_sn": return_sn,
            "omni_shopee_return_solution": "RETURN_AND_REFUND",
        })
        order._shopee_set_return_status(status, abs(order.amount_total))
        if confirm:
            order.action_confirm()
        return order

    def escrow(self, order_sn):
        """Find one escrow of this store."""
        return self.env["omni.shopee.escrow"].search([
            ("store_id", "=", self.shopee_store.id), ("order_sn", "=", order_sn),
        ])

    def sync(self, order_sn, released=True, detail=None, shopee_currency=None):
        """Run the sync job with a real OCA job context and mocked Shopee reads."""
        release = datetime.fromtimestamp(RELEASE_TS, tz=timezone.utc).replace(tzinfo=None) if released else None
        with self.mock_shopee(order_sn, detail=detail, shopee_currency=shopee_currency):
            job = Job(self.shopee_store._shopee_sync_escrow, args=(order_sn,), kwargs={"release_time": release},
                      channel="root.shopee")
            job.store()
            job.perform()
        return self.escrow(order_sn)

    def perform_job(self, method, *args, **kwargs):
        """Use an actual stored OCA job rather than a fabricated job UUID."""
        job = Job(method, args=args, kwargs=kwargs, channel="root.shopee")
        job.store()
        return job.perform()

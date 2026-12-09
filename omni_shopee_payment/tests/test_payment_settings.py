# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-class-docstring,missing-function-docstring
"""Accountant configuration access must never grant marketplace operations."""
from datetime import date, datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command

from .common import ShopeePaymentCase


class TestPaymentSettings(ShopeePaymentCase):
    def test_accountant_settings_preserve_access_boundary(self):
        store = self.shopee_store.with_user(self.accountant)
        self.assertFalse(self.accountant.has_group("omni_core.group_omni_user"))
        store.invalidate_recordset()
        original_fetch = type(store)._fetch_query
        fetched = []

        def fetch_only_accounting(records, query, requested):
            names = {field.name for field in requested}
            if not fetched:
                self.assertEqual(names, {"company_id"})
            self.assertLessEqual(names, {
                "company_id", "shopee_escrow_sync_enabled", "shopee_escrow_start_date", "shopee_wallet_journal_id",
                "shopee_vendor_partner_id", "shopee_fee_clearing_account_id", "shopee_adjustment_account_id",
                "shopee_fee_account_commission_id", "shopee_fee_account_service_id",
                "shopee_fee_account_transaction_id", "shopee_fee_account_ams_id", "shopee_fee_account_shipping_id",
                "shopee_fee_account_return_shipping_id", "shopee_fee_account_other_id", "shopee_payment_tolerance",
                "shopee_escrow_wait_days", "shopee_auto_credit_note", "shopee_return_allowance_account_id",
                "shopee_return_goods_account_id", "shop_tz",
            })
            fetched.append(names)
            return original_fetch(records, query, requested)

        with patch.object(type(store), "_fetch_query", fetch_only_accounting):
            settings = store._shopee_payment_settings()
        self.assertTrue(fetched)
        self.assertEqual(set(settings), {
            "escrow_sync_enabled", "escrow_start_date", "wallet_journal", "vendor_partner",
            "fee_clearing_account", "fee_accounts", "adjustment_account", "payment_tolerance",
            "escrow_wait_days", "auto_credit_note", "return_allowance_account", "return_goods_account", "shop_tz",
        })
        self.assertEqual(settings["wallet_journal"].id, self.wallet.id)
        self.assertEqual(settings["fee_clearing_account"].id, self.clearing.id)
        for value in list(settings.values()) + list(settings["fee_accounts"].values()):
            if hasattr(value, "env"):
                self.assertFalse(value.env.su)
                self.assertEqual(value.env.uid, self.accountant.id)
        self.assertEqual(store._shopee_fee_account("commission").id, self.clearing.id)
        self.assertEqual(store._shopee_fee_account("adjustment").id, self.adjust.id)
        self.assertEqual(store._shopee_payment_config_missing(), [])
        self.assertEqual(store._shopee_local_date(datetime(2026, 9, 28, 17, 30)), date(2026, 9, 29))
        self.assertEqual(store._shopee_day_start_utc(date(2026, 9, 29)), datetime(2026, 9, 28, 17))
        with self.assertRaises(AccessError):
            store.read(["name"])
        with self.assertRaises(AccessError):
            self.foreign_store.with_user(self.accountant)._shopee_payment_settings()
        self.shopee_store.shopee_adjustment_account_id = False
        self.assertEqual(len(store._shopee_payment_config_missing()), 1)
        jobs = self.env["queue.job"].search_count([])
        marker = self.shopee_store.last_receive_orders_datetime
        with self.assertRaises(AccessError):
            store.action_omni_import_orders_now()
        self.assertEqual(self.env["queue.job"].search_count([]), jobs)
        self.assertEqual(self.shopee_store.last_receive_orders_datetime, marker)

    def test_configuration_constraints(self):
        invalid_journal = self.env["account.journal"].create({
            "name": "No outstanding payment settings", "code": "SPNO2", "type": "bank",
            "company_id": self.company.id,
        })
        invalid_journal.inbound_payment_method_line_ids.payment_account_id = False
        foreign = self.env["account.account"].create({
            "name": "Foreign fee", "code": "SPFOR2", "account_type": "expense",
            "company_ids": [Command.set(self.company_b.ids)],
        })
        foreign_journal = self.env["account.journal"].create({
            "name": "Foreign wallet", "code": "SPFW", "type": "bank", "company_id": self.company_b.id,
        })
        foreign_account = self.env["account.account"].create({
            "name": "Foreign outstanding", "code": "SPFO", "account_type": "asset_current", "reconcile": True,
            "company_ids": [Command.set(self.company_b.ids)],
        })
        (foreign_journal.inbound_payment_method_line_ids | foreign_journal.outbound_payment_method_line_ids).write({
            "payment_account_id": foreign_account.id,
        })
        foreign_partner = self.env["res.partner"].create({"name": "Foreign vendor", "company_id": self.company_b.id})
        for values in (
            {"shopee_wallet_journal_id": invalid_journal.id},
            {"shopee_wallet_journal_id": foreign_journal.id},
            {"shopee_fee_clearing_account_id": foreign.id},
            {"shopee_vendor_partner_id": foreign_partner.id},
            {"shopee_return_allowance_account_id": self.adjust.id},
            {"shopee_return_goods_account_id": foreign.id},
            {"shopee_return_allowance_account_id": self.income_account.id,
             "shopee_return_goods_account_id": self.income_account.id},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.shopee_store.write(values)
        self.shopee_store.write({"shopee_return_goods_account_id": self.income_account.id})

    def test_company_isolation_and_sync_cursor(self):
        escrow = self.env["omni.shopee.escrow"].create({
            "store_id": self.shopee_store.id, "order_sn": "COMPANY", "currency_id": self.company.currency_id.id,
        })
        escrow._apply_escrow_detail(self.fixture("26092879W52MN8"))
        history = self.env["omni.shopee.escrow.settlement"].create({
            "escrow_id": escrow.id, "settlement_type": "payment",
        })
        state = self.shopee_store.with_user(self.accountant)._shopee_escrow_sync_state()
        self.assertEqual(self.shopee_store.with_user(self.accountant)._shopee_escrow_sync_state().id, state.id)
        self.assertFalse(self.shopee_store.shopee_escrow_sync_state_ids.last_release_time)
        for record in (escrow, escrow.line_ids[:1], history, state):
            self.assert_company_isolated(record, user=self.accountant_b)
        with self.assertRaises(AccessError):
            self.foreign_store.with_user(self.accountant)._shopee_escrow_sync_state()
        for record in (history, state):
            with self.assertRaises(AccessError):
                record.with_user(self.accountant).write({"posted_at": fields.Datetime.now()} if record == history else {
                    "last_release_time": fields.Datetime.now(),
                })

    def test_escrow_state_helpers(self):
        escrow = self.env["omni.shopee.escrow"].create({
            "store_id": self.shopee_store.id, "order_sn": "STATES", "currency_id": self.company.currency_id.id,
        })
        escrow._sync_state_after_apply()
        self.assertEqual(escrow.state, "pending")
        escrow._apply_escrow_detail(self.fixture("26092879W52MN8"), release_time=datetime(2026, 9, 29))
        escrow._sync_state_after_apply()
        self.assertEqual(escrow.state, "ready")
        self.assertTrue(escrow.ready_since)
        escrow.return_order_sn_list = " A, ,B "
        self.assertEqual(escrow._return_sns(), ["A", "B"])
        escrow.post_release_adjustment = -10
        self.assertEqual(escrow._settlement_amount(), 267133)
        self.assertTrue(escrow._lock_row())
        escrow._wait_or_timeout("waiting")
        self.assertEqual(escrow.state, "ready")
        escrow.ready_since = fields.Datetime.now() - timedelta(days=8)
        escrow._wait_or_timeout("waiting")
        self.assertEqual(escrow.state, "to_review")
        self.assertIn("waiting", escrow.review_reason)
        with self.assertRaises(AccessError):
            escrow.with_user(self.accountant).write({"refund_evidence": {}})
        with self.assertRaises(AccessError):
            self.env["omni.shopee.escrow"].with_user(self.accountant).create({
                "store_id": self.shopee_store.id, "order_sn": "FORGED", "refund_evidence": {},
            })
        escrow._write_posted_settlement({})
        with self.assertRaises(UserError):
            escrow.with_user(self.manager).unlink()

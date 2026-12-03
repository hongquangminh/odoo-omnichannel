# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
import json

from odoo.exceptions import AccessError

from ..const import REFUND_EVIDENCE_KEY, _REFUND_EVIDENCE_GRANT
from .common import ShopeePaymentCase


class TestRefundEvidenceGrant(ShopeePaymentCase):
    """SEC-79: the refund evidence is writable only with the module sentinel, never with a forgeable value."""

    def setUp(self):
        super().setUp()
        self.posted = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'EVI1',
            'currency_id': self.env.company.currency_id.id,
        })
        self.posted._apply_escrow_detail(self.fixture('26092879W52MN8'))
        self.posted.write({'state': 'posted'})  # superuser in setUp
        self.before = self.posted.refund_evidence
        self.forged_evidence = {'order_sn': 'EVI1', 'return_order_sn_list': ['FORGED']}

    def _assert_untouched(self):
        self.assertEqual(self.posted.refund_evidence, self.before)

    def test_forged_context_without_sudo_is_refused(self):
        for user in (self.accountant, self.manager):
            escrow = self.posted.with_user(user).with_context(**{REFUND_EVIDENCE_KEY: True})
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                escrow.write({'refund_evidence': self.forged_evidence})
        self._assert_untouched()

    def test_forged_context_through_sudo_is_refused(self):
        # sudo() keeps the caller context: a client-forged key plus any server-side sudo() must not unlock.
        forged = (True, 1, '1', 'true', REFUND_EVIDENCE_KEY, {'x': 1}, [1], None, object())
        for value in forged:
            escrow = self.posted.with_user(self.manager).with_context(**{REFUND_EVIDENCE_KEY: value}).sudo()
            with self.subTest(value=value):
                self.assertFalse(escrow._refund_evidence_allowed())
                with self.assertRaises(AccessError):
                    escrow.write({'refund_evidence': self.forged_evidence})
        self._assert_untouched()

    def test_forged_context_survives_an_rpc_round_trip_still_refused(self):
        rpc_context = json.loads(json.dumps({REFUND_EVIDENCE_KEY: True, 'shopee_refund_evidence_update': '1'}))
        escrow = self.posted.with_user(self.manager).with_context(**rpc_context)
        with self.assertRaises(AccessError):
            escrow.write({'refund_evidence': self.forged_evidence})
        with self.assertRaises(AccessError):
            escrow.sudo().write({'refund_evidence': self.forged_evidence})
        self._assert_untouched()

    def test_the_grant_cannot_be_serialized(self):
        with self.assertRaises(TypeError):
            json.dumps({REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT})

    def test_grant_needs_the_sentinel_and_su(self):
        escrow = self.posted
        self.assertTrue(escrow.sudo().with_context(**{REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT})
                        ._refund_evidence_allowed())
        # the sentinel alone, without server-side elevation, is not a grant
        self.assertFalse(escrow.with_user(self.manager).with_context(
            **{REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT})._refund_evidence_allowed())
        # su without the key, or with a forgeable value, is not a grant
        self.assertFalse(escrow.sudo()._refund_evidence_allowed())
        self.assertFalse(escrow.sudo().with_context(**{REFUND_EVIDENCE_KEY: True})._refund_evidence_allowed())

    def test_the_unfreeze_grant_does_not_open_the_refund_evidence(self):
        # Each sentinel is its own key: the settlement grant is not a refund evidence grant, nor the reverse.
        escrow = self.posted.sudo().with_context(shopee_escrow_unfreeze=_REFUND_EVIDENCE_GRANT)
        self.assertFalse(escrow._unfreeze_allowed())
        with self.assertRaises(AccessError):
            self.posted._sudo_unfrozen().write({'refund_evidence': self.forged_evidence})
        self._assert_untouched()

    def test_refresh_still_writes_the_evidence(self):
        detail = {'order_sn': 'EVI1', 'return_order_sn_list': ['R-EVI']}
        self.posted._refresh_refund_evidence(detail)
        self.assertEqual(self.posted.refund_evidence, detail)

    def test_refresh_ignores_a_forged_caller_context(self):
        # The internal path sets its own grant, whatever the caller sent in the context.
        detail = {'order_sn': 'EVI1', 'return_order_sn_list': ['R-EVI']}
        for value in (True, '1', None, False):
            escrow = self.posted.with_user(self.manager).with_context(**{REFUND_EVIDENCE_KEY: value})
            with self.subTest(value=value):
                escrow.sudo()._refresh_refund_evidence(detail)
                self.assertEqual(self.posted.refund_evidence, detail)
                self.posted.sudo().with_context(**{REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT}).write(
                    {'refund_evidence': self.before})

    def test_direct_write_with_the_real_grant_works_only_when_elevated(self):
        detail = {'order_sn': 'EVI1', 'return_order_sn_list': ['R-DIRECT']}
        grant = {REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT}
        with self.assertRaises(AccessError):
            self.posted.with_user(self.manager).with_context(**grant).write({'refund_evidence': detail})
        self.posted.sudo().with_context(**grant).write({'refund_evidence': detail})
        self.assertEqual(self.posted.refund_evidence, detail)

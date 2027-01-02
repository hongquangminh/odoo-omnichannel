# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Hooks of the escrow settlement for the wallet: the order lock and the reopening of matched transactions."""
from odoo import models


class OmniShopeeEscrow(models.Model):
    """Escrow posting and wallet processing of one order are serialized through the order lock."""

    _inherit = 'omni.shopee.escrow'

    def _settlement_preflight(self, inbound):
        """Take (and write) the order lock before the escrow payment is posted, and refuse while the wallet money
        of the order sits in the suspense account. The lock row is written even when nothing is refused, so a wallet
        handler deciding on the same order at the same time is serialized against this posting."""
        problem = super()._settlement_preflight(inbound)
        return problem or self._shopee_reopen_blocker()

    def _shopee_reopen_blocker(self):
        problem = super()._shopee_reopen_blocker()
        if problem:
            return problem
        # Caller's own env: the lock is raw SQL on the caller's cursor and the booking search uses their rights.
        locks = self.env['omni.shopee.wallet.order.lock']
        locks._acquire(self.store_id, self.order_sn)
        suspense = locks._active_suspense_txs(self.store_id.id, self.order_sn)  # not only suspense_tx_id
        if suspense:
            return self.env._(
                'The wallet money of the order is booked to the suspense account (transaction %s); handle it from '
                'the suspense account instead of creating a payment.', ', '.join(suspense.mapped('transaction_id')))
        return False

    def _cancel_settlement_unfrozen(self, reason):
        """Before the escrow payment is cancelled, reopen the wallet transactions matched to it: they would keep
        pointing to a cancelled payment. Reached only through ``action_cancel_settlement`` (manager checked and
        escrow locked there), so the lock order stays escrow, order, transaction."""
        # A stale snapshot can miss the first match. Check the order version before searching.
        self.env['omni.shopee.wallet.order.lock']._acquire(self.store_id, self.order_sn)
        transactions = self.env['omni.shopee.wallet.transaction']
        matched = transactions.search([('escrow_id', '=', self.id), ('state', '=', 'matched')])
        if matched:
            matched._lock_tx()
            with transactions._wallet_grant(*matched):  # the transactions only: no payment or move is written here
                matched._wallet_write({
                    'state': 'new', 'escrow_id': False, 'payment_id': False, 'order_id': False,
                    'review_kind': False, 'review_reason': False})
            for tx in matched:
                tx.message_post(body=self.env._(
                    'Escrow %(sn)s was unreconciled (%(reason)s): the wallet transaction is open again to be '
                    'matched.', sn=self.order_sn, reason=reason))
        return super()._cancel_settlement_unfrozen(reason)

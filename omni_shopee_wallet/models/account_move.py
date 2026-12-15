# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,abstract-method
"""Guards that keep wallet documents out of reach of ordinary accounting actions."""
from collections import defaultdict

from odoo import fields, models

from ..const import WALLET_MOVE_IDENTITY_FIELDS, WALLET_PAYMENT_STATES


class AccountMove(models.Model):
    """Posting, reset, cancel, reverse and delete of a wallet document go through the wallet guard."""

    _inherit = 'account.move'

    def _shopee_wallet_guard(self):
        """A document carrying wallet money changes only through the wallet's own actions (a grant) or through
        the escrow "Cancel reconciliation", which detaches the wallet transaction first."""
        self.env['omni.shopee.wallet.transaction']._shopee_wallet_documents_guard(moves=self)

    def _shopee_wallet_mark_dirty(self):
        """A posted or reset entry on a wallet account changes every balance check from its date on."""
        if not self:
            return
        # sudo: stores and journals are not readable by accounting users; only account ids are read.
        stores = self.env['omni.store'].sudo().search([
            ('shopee_wallet_sync_enabled', '=', True),
            ('company_id', 'in', self.company_id.ids),
        ])
        by_account = defaultdict(list)
        for store in stores:
            account = store.shopee_wallet_journal_id.default_account_id
            if account:
                by_account[store.company_id.id, account.id].append(store.id)
        if not by_account:
            return
        vals = []
        for move in self:
            for account_id in set(move.line_ids.account_id.ids):
                store_ids = by_account.get((move.company_id.id, account_id), ())
                vals += [{'store_id': store_id, 'date': move.date} for store_id in store_ids]
        if vals:
            # sudo: insert-only worklist nobody writes by hand.
            self.env['omni.shopee.wallet.dirty.date'].sudo().create(vals)

    def write(self, vals):
        """``write({'state': ...})`` over RPC reaches a posted entry without ``button_draft``: every way into or
        out of ``posted`` is checked here, and so are the fields that say whose money the document is (always
        over the whole batch, whatever the other records of it do). A date edited on a posted entry marks the
        day it leaves and the day it reaches."""
        if set(WALLET_MOVE_IDENTITY_FIELDS).intersection(vals):
            self._shopee_wallet_guard()
        posting = 'state' in vals and self.filtered(
            lambda move: move.state != vals['state'] and 'posted' in (move.state, vals['state']))
        entering = self.browse()
        if posting:
            posting._shopee_wallet_guard()
            posting.filtered(lambda move: move.state == 'posted')._shopee_wallet_mark_dirty()
            entering = posting.filtered(lambda move: move.state != 'posted')
        # Leaving ``posted`` marked the old day above. Entering it is marked here, after the write, because Odoo's
        # own ``_post`` is a ``write({'state': 'posted'})`` (so a direct write cannot be refused, only noticed) and
        # the date and lines are final only then.
        dated = self.browse()
        if 'date' in vals:
            new_date = fields.Date.to_date(vals['date'])
            dated = self.filtered(lambda move: move.state == 'posted' and move.date != new_date
                                  and vals.get('state', 'posted') == 'posted')
            dated._shopee_wallet_mark_dirty()
        result = super().write(vals)
        dated._shopee_wallet_mark_dirty()
        entering._shopee_wallet_mark_dirty()
        return result

    def button_draft(self):
        """Reset to draft, refused for a wallet document."""
        self._shopee_wallet_guard()  # before Odoo's own side effects
        return super().button_draft()

    def button_cancel(self):
        """Cancel, refused for a wallet document."""
        self._shopee_wallet_guard()
        return super().button_cancel()

    def unlink(self):
        self._shopee_wallet_guard()  # before anything is marked or deleted
        self.filtered(lambda move: move.state == 'posted')._shopee_wallet_mark_dirty()
        return super().unlink()

    def _reverse_moves(self, default_values_list=None, cancel=False):
        self._shopee_wallet_guard()
        return super()._reverse_moves(default_values_list=default_values_list, cancel=cancel)


class AccountPayment(models.Model):
    """Payments of the wallet keep their state and their move."""

    _inherit = 'account.payment'

    def write(self, vals):
        """Same rule on the payment: ``write({'state': 'canceled'})`` would leave a posted move behind a payment
        the wallet then reads as cancelled; the link to its move never changes."""
        guard = self.env['omni.shopee.wallet.transaction']._shopee_wallet_documents_guard
        if 'move_id' in vals:
            guard(payments=self)
        elif 'state' in vals and vals['state'] not in WALLET_PAYMENT_STATES:
            leaving = self.filtered(lambda payment: payment.state in WALLET_PAYMENT_STATES)
            if leaving:
                guard(payments=leaving)
        return super().write(vals)

    def unlink(self):
        self.env['omni.shopee.wallet.transaction']._shopee_wallet_documents_guard(payments=self)
        return super().unlink()

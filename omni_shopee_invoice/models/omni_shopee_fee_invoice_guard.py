# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Ownership lookup for the state guards on accounting documents."""

from odoo import api, models


class ShopeeFeeInvoiceGuard(models.Model):
    """Say which accounting documents belong to the fee invoice flow."""

    _inherit = 'omni.shopee.fee.invoice'

    @api.model
    def _shopee_invoice_guard_scope(self, moves):
        """Which of ``moves`` belong to the settlement flow and how strictly.

        ``'billed'``: the bill of a ``billed`` invoice. ``'frozen'``: the bill of a ``settling`` or ``settled``
        invoice, and the refund or variance entry of a settlement still in force (``cancelled_at`` empty). The
        answer is a query on indexed columns, not a tag stored on the move.
        """
        ids = [move_id for move_id in moves.ids if isinstance(move_id, int)]
        if not ids:
            return {}
        scope = {}
        # Billing and sales users cannot read invoices: look up ownership by id, state and name only.
        for row in self.sudo().search_read([('bill_id', 'in', ids)], ['bill_id', 'state', 'name']):
            if row['state'] != 'draft':
                scope[row['bill_id'][0]] = ('billed' if row['state'] == 'billed' else 'frozen', row['name'])
        # Same reason: the settlement of an entry is invisible to the user editing the entry. Plain rows, no recordset.
        rows = self.env['omni.shopee.fee.invoice.settlement'].sudo().search_read(
            ['|', ('writeoff_move_id', 'in', ids), ('refund_move_id', 'in', ids), ('cancelled_at', '=', False)],
            ['invoice_id', 'writeoff_move_id', 'refund_move_id'])
        for row in rows:
            for move in (row['writeoff_move_id'], row['refund_move_id']):
                if move and move[0] in ids:
                    scope[move[0]] = ('frozen', row['invoice_id'][1])
        return scope

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Sale links and refund evidence ported from XEDAP P/ at 7c945c2."""
from odoo import api, fields, models


class SaleOrder(models.Model):
    """Expose escrow evidence without widening store access."""

    _inherit = 'sale.order'

    omni_shopee_escrow_ids = fields.One2many('omni.shopee.escrow', 'order_id', string='Shopee Escrow')
    omni_shopee_escrow_count = fields.Integer(compute='_compute_omni_shopee_escrow_count')

    @api.depends('omni_shopee_escrow_ids')
    def _compute_omni_shopee_escrow_count(self):
        for order in self:
            order.omni_shopee_escrow_count = len(order.omni_shopee_escrow_ids)

    def _shopee_is_return(self):
        self.ensure_one()
        return self.omni_is_return and bool(self.omni_shopee_return_sn)

    def _shopee_refund_escrows(self):
        """Released escrows of the origin order that list this return (sudo: triggers run as any user)."""
        self.ensure_one()
        # Billing triggers read escrow evidence only for the linked origin.
        escrows = self.sudo().omni_return_origin_id.omni_shopee_escrow_ids.filtered('release_time')
        return escrows.filtered(lambda escrow: self.omni_shopee_return_sn in escrow._return_sns())

    def _shopee_refund_settled(self):
        """Shopee really refunded this return (Phase 9 acceptance findings).

        Shopee's return status stays ACCEPTED long after the refund, so Shopee's REFUND_PAID report (remembered
        in ``omni_shopee_refund_paid``) is one signal among three: the released escrow deducted it
        (``seller_return_refund``, refund before completion), or the escrow was settled and Shopee took money
        back after the release (refund after completion; the credit note then comes after the settlement,
        spec §5.3). CLOSED alone proves nothing (D8, 22/10/2026)."""
        self.ensure_one()
        if self.omni_shopee_refund_paid:
            return True
        # Billing triggers inspect fresh evidence on the linked origin only.
        if any(escrow._has_fresh_refund_evidence(self.omni_shopee_return_sn)
               for escrow in self.sudo().omni_return_origin_id.omni_shopee_escrow_ids):
            return True
        for escrow in self._shopee_refund_escrows():
            if escrow._proves_listed_refunds(escrow._return_sns(), escrow.seller_return_refund, 'return_refund'):
                return True
            if escrow.state == 'posted' and escrow._proves_listed_refunds(
                    escrow._return_sns(), escrow.post_release_adjustment, 'claw_back'):
                return True
        return False

    def _shopee_credit_note_safely(self):
        """Task 8 implements credit notes; keep the Task 6 sync interface inert."""
        return None

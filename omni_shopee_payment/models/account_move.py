# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Sale links and refund evidence ported from XEDAP P/ at 7c945c2."""
import logging

from odoo import models

from .sale_order import BUSINESS_ERRORS

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    """Re-evaluate returns and escrow when customer documents are posted."""
    _inherit = 'account.move'

    def _post(self, soft=True):
        posted = super()._post(soft)
        origins = posted.filtered(lambda m: m.move_type == 'out_invoice').line_ids.sale_line_ids.order_id
        returns = origins.omni_return_order_ids.filtered(lambda r: r.omni_shopee_return_sn and r.state == 'sale')
        if returns:
            returns._shopee_credit_note_safely()  # trigger (c)
        refunds = posted.filtered(lambda m: m.move_type == 'out_refund')
        if refunds:
            # sudo: Billing may lack access to the return orders linked to the posted refunds.
            refunds.sudo().line_ids.sale_line_ids.order_id.filtered(
                lambda o: o.omni_is_return and o.omni_shopee_return_sn)._shopee_close_rraoc_escrow_wait_alert()
            refunds._shopee_reevaluate_escrows()  # trigger (e), spec §5.3
        return posted

    def _shopee_reevaluate_escrows(self):
        """A posted credit note of a Shopee order (direct, or through its return SO) re-evaluates the
        origin's escrow: ``ready`` → try to settle, ``posted`` → post-release flag (spec §5.3).

        Covers credit notes posted by hand from a draft, which no other trigger sees. sudo: the user
        posting the note may have no access to escrows; the escrow work itself is the same as the
        cron's. Business errors are isolated so the credit note still posts; transient errors
        propagate (spec §5.1 error policy).
        """
        # Credit-note posting may run as Billing: inspect only its linked sale orders.
        orders = self.sudo().line_ids.sale_line_ids.order_id
        origins = orders.filtered(lambda o: o.omni_is_return).omni_return_origin_id | orders.filtered(
            lambda o: not o.omni_is_return)
        origins = origins.filtered(lambda o: o.omni_store_id.channel == 'shopee')
        if not origins:
            return
        try:
            with self.env.cr.savepoint():
                # Re-evaluate only the linked Shopee origins under accounting privileges.
                self.env['omni.shopee.escrow'].sudo()._reevaluate_for_origin(origins)
        except BUSINESS_ERRORS as ex:
            self.env['omni.store']._omni_reraise_if_transient(ex)
            _logger.warning('Shopee escrow re-evaluation after credit note failed [%s]', type(ex).__name__)

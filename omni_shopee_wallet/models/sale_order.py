# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""A failed-delivery fee (FSF) can reach the wallet before the order is synchronized or classified as COD."""
from odoo import models

from ..const import T_FSF


class SaleOrder(models.Model):
    """When a COD order becomes findable by its marketplace code, the FSF already booked for it is applied."""

    _inherit = 'sale.order'

    def write(self, vals):
        reclassified = self.browse()
        if vals.get('omni_payment_type') == 'cod':
            # sudo: the user classifying the order may not read stores; only the channel is looked at.
            reclassified = self.filtered(
                lambda order: order.omni_payment_type != 'cod' and order.sudo().omni_store_id.channel == 'shopee')
        result = super().write(vals)
        # sudo: sales users may lack omni.store/wallet read ACL when order payment type changes.
        for order in reclassified.sudo():
            store = order.omni_store_id
            order_sn = order._omni_to_external(store)
            if order_sn:  # not mapped yet: _omni_create_mapping applies the fees once it is
                order._omni_apply_late_failed_deliveries(store, order_sn, include_linked=True)
        return result

    def _omni_create_mapping(self, store, code, name=None, reference=None, parent=None):
        mapping = super()._omni_create_mapping(store, code, name=name, reference=reference, parent=parent)
        if self.omni_payment_type == 'cod' and store.channel == 'shopee':
            self._omni_apply_late_failed_deliveries(store, str(code))
        return mapping

    def _omni_late_failed_deliveries(self, store, order_sn, include_linked=False):
        """Booked or manually handled FSF transactions of this store that name ``order_sn`` and have no order yet.
        Once linked they are no longer candidates: that is what makes the mapping run once.
        ``include_linked``: also those the wallet already linked to this order while it was not COD (it reported
        nothing then); only for an order that has just become COD."""
        order_ids = [False, self.id] if include_linked else [False]
        # sudo: the order sync user is not necessarily an accountant; only these transactions' order link is set.
        return self.env['omni.shopee.wallet.transaction'].sudo().search([
            ('store_id', '=', store.id), ('transaction_type', '=', T_FSF),
            '|', ('state', '=', 'booked'),
            '&', ('state', '=', 'skipped'), '&', ('skip_reason', '=', 'manual'), ('amount', '<', 0),
            ('ref_order_sn', '=', order_sn), ('order_id', 'in', order_ids)])

    def _omni_apply_late_failed_deliveries(self, store, order_sn, include_linked=False):
        """Link the FSF booked before this order was COD (or known), mark the order ``failed_loss`` and open one
        alert per transaction (the alert rule opens no second one). The one path of the order import and of the
        reclassification as COD. Returns the transactions handled."""
        self.ensure_one()
        # Same lock as the wallet handler (store, order SN): either the handler sees this order, or this call
        # sees the transaction the handler booked, never neither.
        self.env['omni.shopee.wallet.order.lock']._acquire(store, order_sn)
        transactions = self._omni_late_failed_deliveries(store, order_sn, include_linked)
        unlinked = transactions.filtered(lambda transaction: not transaction.order_id)
        if unlinked:
            with unlinked._wallet_grant(*unlinked):  # order_id is frozen once booked: this link is the exception
                unlinked._wallet_write({'order_id': self.id})
        for transaction in transactions:
            transaction._report_cod_failed_delivery(self, order_sn, sudo_alert=True)
        return transactions

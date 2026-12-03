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
        reclassified._omni_apply_booked_failed_deliveries()
        return result

    def _omni_create_mapping(self, store, code, name=None, reference=None, parent=None):
        mapping = super()._omni_create_mapping(store, code, name=name, reference=reference, parent=parent)
        if self.omni_payment_type == 'cod' and store.channel == 'shopee':
            self._omni_apply_late_failed_deliveries(store, str(code))
        return mapping

    def _omni_late_failed_deliveries(self, store, order_sn):
        """Booked FSF transactions of this store that name ``order_sn`` but were booked before the order was
        known (no order on them yet). Once linked they are no longer candidates: that is what makes it run once."""
        # sudo: the order sync user is not necessarily an accountant; only these transactions' order link is set.
        return self.env['omni.shopee.wallet.transaction'].sudo().search([
            ('store_id', '=', store.id), ('transaction_type', '=', T_FSF), ('state', '=', 'booked'),
            ('order_id', '=', False), ('ref_order_sn', '=', order_sn)])

    def _omni_apply_late_failed_deliveries(self, store, order_sn):
        """Link the FSF booked before this COD order existed, mark the order ``failed_loss`` and open one alert
        per transaction. Returns the transactions handled."""
        self.ensure_one()
        # Same lock as the wallet handler (store, order SN): either the handler sees this order, or this call
        # sees the transaction the handler booked, never neither.
        self.env['omni.shopee.wallet.order.lock']._acquire(store, order_sn)
        transactions = self._omni_late_failed_deliveries(store, order_sn)
        if not transactions:
            return transactions
        with transactions._wallet_grant(*transactions):  # order_id is frozen once booked: this link is the exception
            transactions._wallet_write({'order_id': self.id})
        for transaction in transactions:
            transaction._report_cod_failed_delivery(self, order_sn, sudo_alert=True)
        return transactions

    def _omni_apply_booked_failed_deliveries(self):
        """Orders that just became COD: an FSF booked while they were ``unknown`` is already linked to them (the
        wallet found the order) but reported nothing, as the order was not COD. Report it now, once: the status
        is set to ``failed_loss`` and the alert rule of the wallet does not open a second to-do."""
        transactions_model = self.env['omni.shopee.wallet.transaction'].sudo()
        for order in self.sudo():
            store = order.omni_store_id
            order_sn = order._omni_to_external(store) if store else False
            if not order_sn:
                continue  # not mapped yet: _omni_create_mapping applies the fees once it is
            # Same lock as the wallet handler: either it sees this order as COD, or this call sees its booking.
            self.env['omni.shopee.wallet.order.lock']._acquire(store, order_sn)
            for transaction in transactions_model.search([
                    ('order_id', '=', order.id), ('transaction_type', '=', T_FSF), ('state', '=', 'booked')]):
                transaction._report_cod_failed_delivery(order, order_sn, sudo_alert=True)

# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""A failed-delivery fee (FSF) can reach the wallet before the order it is about is synchronized."""
from odoo import models

from ..const import T_FSF


class SaleOrder(models.Model):
    """When a COD order becomes findable by its marketplace code, the FSF already booked for it is applied."""

    _inherit = 'sale.order'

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

    def _omni_apply_late_failed_deliveries(self, store, order_sn, alert=True):
        """Link the FSF booked before this COD order existed, mark the order ``failed_loss`` and (``alert``) open
        one alert per transaction. Returns the transactions handled. ``alert=False``: history, status only."""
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
            if alert:
                transaction._report_cod_failed_delivery(self, order_sn, sudo_alert=True)
            else:
                self._omni_set_cod_status('failed_loss')
        return transactions

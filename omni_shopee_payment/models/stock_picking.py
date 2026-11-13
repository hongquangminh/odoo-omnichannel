# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Sale links and refund evidence ported from XEDAP P/ at 7c945c2."""
import logging

from odoo import models


_logger = logging.getLogger(__name__)


class StockPicking(models.Model):
    """Create the credit note after return goods are received."""
    _inherit = 'stock.picking'

    def _action_done(self):
        res = super()._action_done()
        if self.env.user.has_group('account.group_account_invoice'):
            returns = self.filtered(lambda p: p.state == 'done').move_ids.sale_line_id.order_id.filtered(
                lambda o: o.omni_is_return and o.omni_shopee_return_sn)
            for order in returns:
                try:
                    with self.env.cr.savepoint():
                        order._shopee_credit_note_safely()  # trigger (b); otherwise Stage C recovers it.
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    # Stock receipt must survive accounting failures; Stage C retries separately.
                    _logger.warning('Shopee return %s: receipt credit note postponed [%s]', order.id, type(ex).__name__)
        return res

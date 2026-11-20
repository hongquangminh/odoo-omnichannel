# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Refresh the missing-component activity after any user validates a kit return receipt."""
import logging

from odoo import models

_logger = logging.getLogger(__name__)


class StockPicking(models.Model):
    """Every receipt validation, not only the accountant's, keeps the kit activity current."""

    _inherit = "stock.picking"

    def _action_done(self):
        res = super()._action_done()
        returns = self.filtered(lambda p: p.state == "done").move_ids.sale_line_id.order_id.filtered(
            lambda order: order.omni_is_return and order.omni_shopee_return_sn)
        for order in returns:
            try:
                with self.env.cr.savepoint():
                    if any(line._omni_is_kit_return_line() for line in order.order_line):
                        order._omni_kit_missing_activity()
            except Exception as ex:  # pylint: disable=broad-exception-caught
                # The stock receipt must survive an activity failure; log the class only, never the message.
                _logger.warning("Shopee return %s: kit missing activity skipped [%s]", order.id, type(ex).__name__)
        return res

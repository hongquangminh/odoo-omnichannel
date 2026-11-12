# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-module-docstring,missing-class-docstring
# pylint: disable=missing-function-docstring
# pylint: disable=too-many-arguments,too-many-positional-arguments
from odoo import models


class StockRule(models.Model):
    _inherit = 'stock.rule'

    def _get_stock_move_values(
        self, product_id, product_qty, uom_id, location_dest_id, name, origin, company_id, values
    ):
        move_values = super()._get_stock_move_values(
            product_id, product_qty, uom_id, location_dest_id, name, origin, company_id, values
        )
        if values.get('omni_return_location_id'):
            move_values['location_id'] = values['omni_return_location_id']
        return move_values

# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-module-docstring,missing-class-docstring
# pylint: disable=missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
from odoo import models


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    def _prepare_procurement_values(self):
        values = super()._prepare_procurement_values()
        order = self.order_id
        if (order.omni_is_return and order.omni_shopee_return_dest_location_id
                and order.warehouse_id.delivery_steps == 'ship_only'
                and order.omni_shopee_return_dest_location_id.parent_path.startswith(
                    order.warehouse_id.view_location_id.parent_path)):
            values['omni_return_location_id'] = order.omni_shopee_return_dest_location_id.id
        return values

    def _omni_skip_return_quantity_check(self):
        self.ensure_one()
        return bool(self.order_id.omni_shopee_return_sn and self.order_id.state in ('draft', 'sent'))

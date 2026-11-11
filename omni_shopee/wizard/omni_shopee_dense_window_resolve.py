# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,abstract-method
"""Shopee dense window resolve wizard."""
import re

from odoo import fields, models
from odoo.exceptions import UserError

from ..models.omni_shopee_import_hold import _check_manager


class OmniShopeeDenseWindowResolve(models.TransientModel):
    """Wizard to start or resume dense window recovery."""

    _name = 'omni.shopee.dense.window.resolve'
    _description = 'Shopee: đối chiếu cửa sổ dày'
    _check_company_auto = True

    hold_id = fields.Many2one(
        'omni.shopee.import.hold',
        string='Lần nhập giữ mốc',
        required=True,
        check_company=True,
        domain="[('state', '=', 'held')]",
    )
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        related='hold_id.company_id',
        store=True,
        readonly=True,
    )
    pasted_order_sns = fields.Text(
        string='Mã đơn từ Seller Center (tuỳ chọn)',
        help='Mỗi dòng một mã. Chỉ là nguồn phụ: không thay được quét lịch sử và không tự xác nhận được.',
    )

    def action_start(self):
        """Start recovery process for held dense windows."""
        self.ensure_one()
        _check_manager(self.env)
        hold = self.hold_id
        hold.check_access('read')
        if hold.state != 'held':
            raise UserError(self.env._('Chỉ đối chiếu được lần nhập đang giữ mốc.'))
        hold._shopee_reopen_stale()
        pasted = list(dict.fromkeys(sn for sn in re.split(r'[\s,;]+', self.pasted_order_sns or '') if sn))
        hold.line_ids.filtered(lambda line: line.state == 'open')._shopee_recovery_start(pasted)
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'omni.shopee.import.hold',
            'res_id': hold.id,
            'view_mode': 'form',
            'target': 'current',
        }

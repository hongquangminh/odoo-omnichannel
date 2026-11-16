# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=abstract-method
from odoo import api, fields, models
from odoo.exceptions import AccessError


class OmniShopeeOrderSkippedConfirm(models.TransientModel):
    _name = 'omni.shopee.order.skipped.confirm'
    _description = 'Confirm Shopee Order Belongs to Legacy System'
    _check_company_auto = True

    skipped_ids = fields.Many2many(
        'omni.shopee.order.skipped',
        string='Order',
        required=True,
        check_company=True,
    )
    company_id = fields.Many2one(
        'res.company',
        compute='_compute_company_id',
        store=True,
        readonly=True,
    )
    mode = fields.Selection(
        [('confirm', 'Confirm Legacy System'), ('unconfirm', 'Undo Confirmation')],
        string='Action',
        required=True,
        default='confirm',
    )
    note = fields.Text(string='Review Evidence / Reason', required=True)

    @api.depends('skipped_ids.company_id')
    def _compute_company_id(self):
        for rec in self:
            rec.company_id = rec.skipped_ids[:1].company_id or self.env.company

    def action_apply(self):
        self.ensure_one()
        if not (self.env.user.has_group('account.group_account_user')
                or self.env.user.has_group('omni_core.group_omni_manager')):
            raise AccessError(self.env._('Only accountants or administrators may perform this action.'))
        self.skipped_ids.sudo(False).check_access('read')
        if self.mode == 'confirm':
            self.skipped_ids._shopee_confirm_legacy(self.note)
        else:
            self.skipped_ids._shopee_unconfirm_legacy(self.note)
        return {'type': 'ir.actions.act_window_close'}

# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Form helpers and wizard openers of the Shopee fee invoice."""

from odoo import api, fields, models

from ..const import INVOICE_FEE_TYPES


class ShopeeFeeInvoiceUi(models.Model):
    """What the invoice form shows beyond the stored fields, and the buttons that open a wizard."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    bill_state = fields.Selection(related='bill_id.state', string='Bill Status')
    job_state = fields.Char(compute='_compute_job_state', string='Settlement Job Status')

    @api.depends('state', 'settle_job_uuid')
    def _compute_job_state(self):
        for invoice in self:
            invoice.job_state = invoice._settle_job().state if invoice.id and invoice.state == 'settling' else False

    def action_open_confirm_wizard(self):
        """Show the figures of the settlement before it is confirmed (manager only)."""
        self.ensure_one()
        self._check_manager()
        preview = self._settlement_preview()
        decision = preview['decision']
        labels = dict(INVOICE_FEE_TYPES)
        money = self.company_id.currency_id.format
        type_lines = '\n'.join(
            self.env._('%(type)s (%(key)s): invoice %(g)s, itemised %(b)s, refunds %(r)s, Odoo %(d)s, variance %(v)s',
                       type=self.env._(labels[line.fee_type]), key=line.fee_type, g=money(line.amount_total),
                       b=money(preview['billed'].get(line.fee_type, 0.0)),
                       r=money(preview['refunds'].get(line.fee_type, 0.0)),
                       d=money(preview['expected'].get(line.fee_type, 0.0)),
                       v=money(preview['type_variances'].get(line.fee_type, 0.0)))
            for line in self.line_ids if line.fee_type)
        wizard = self.env['omni.shopee.fee.invoice.confirm.wizard'].create({
            'invoice_id': self.id, 'invoice_total': preview['G'], 'refund_total': preview['R'],
            'candidates_total': preview['D'], 'variance': preview['V'], 'candidate_count': preview['count'],
            'type_lines': type_lines, 'mode': decision['mode'], 'resolution': decision['resolution'],
            'needs_ack': decision['needs_ack'], 'blockers': '\n'.join(preview['blockers']) or False})
        return {'type': 'ir.actions.act_window', 'res_model': wizard._name, 'res_id': wizard.id,
                'view_mode': 'form', 'target': 'new'}

    def action_open_reason_wizard(self):
        """Ask for the reason of a cancellation (manager only)."""
        self.ensure_one()
        self._check_manager()
        return {'type': 'ir.actions.act_window', 'res_model': 'omni.shopee.fee.invoice.reason.wizard',
                'view_mode': 'form', 'target': 'new',
                'context': {'default_invoice_id': self.id,
                            'default_kind': self.env.context.get('reason_action', 'cancel_settlement')}}

    def action_open_itemised_wizard(self):
        """Load the itemised list of this invoice."""
        self.ensure_one()
        self._check_accountant()
        return {'type': 'ir.actions.act_window', 'res_model': 'omni.shopee.fee.invoice.itemised.wizard',
                'view_mode': 'form', 'target': 'new', 'context': {'default_invoice_id': self.id}}

    def action_open_store_wizard(self):
        """Change the store of this invoice (the wizard lists the stores of the allowed companies)."""
        self.ensure_one()
        self._check_accountant()
        return {'type': 'ir.actions.act_window', 'res_model': 'omni.shopee.fee.invoice.store.wizard',
                'view_mode': 'form', 'target': 'new', 'context': {'default_invoice_id': self.id}}

    def action_open_items(self):
        """The itemised rows of this invoice, grouped by reconciliation status."""
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'name': self.env._('Itemised Rows %s', self.name),
                'res_model': 'omni.shopee.fee.invoice.item', 'view_mode': 'list,form',
                'domain': [('invoice_id', '=', self.id)],
                'context': {'search_default_group_status': 1, 'create': False}}

from odoo import _, models
from odoo.exceptions import UserError


class DemoModel(models.Model):
    _name = 'demo.model'

    def action_fail(self):
        raise UserError(_('Legacy gettext import should fail this check.'))

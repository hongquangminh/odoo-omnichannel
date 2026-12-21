from odoo import models
from odoo.exceptions import UserError
from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)
LABEL = _lt('Pure Python constant label.')


class DemoModel(models.Model):
    _name = 'demo.model'

    def action_ok(self):
        raise UserError(self.env._('Odoo 20 env gettext passes this check.'))

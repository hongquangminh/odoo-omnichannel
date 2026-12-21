from odoo import models
from odoo.tools import SQL


class DemoModel(models.Model):
    _name = 'demo.model'

    def action_ok(self, col):
        self.env.cr.execute(SQL('SELECT %s FROM demo_model WHERE id = %s', SQL.identifier(col), self.id))

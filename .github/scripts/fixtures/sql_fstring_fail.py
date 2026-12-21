from odoo import models


class DemoModel(models.Model):
    _name = 'demo.model'

    def action_fail(self, col):
        self.env.cr.execute(f'SELECT {col} FROM demo_model WHERE id = %s', [self.id])

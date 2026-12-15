"""Failing fixture for check_sudo_explained.py: unexplained .sudo() call."""


class DemoModel:
    def bad_sudo_search(self, rec):
        return self.env["mail.activity"].sudo().search([("res_id", "=", rec.id)])

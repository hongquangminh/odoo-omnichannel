"""Passing fixture for check_sudo_explained.py: .sudo(False) and explained .sudo()."""


class DemoModel:
    def good_sudo_search(self, rec):
        self.sudo(False).check_access("read")
        # System activity lookup scoped to the locked record.
        return self.env["mail.activity"].sudo().search([("res_id", "=", rec.id)])

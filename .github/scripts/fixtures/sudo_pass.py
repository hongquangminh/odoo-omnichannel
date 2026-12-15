"""Passing fixture for check_sudo_explained.py: .sudo(False) and explained .sudo()."""


class DemoModel:
    def good_sudo_search(self, rec):
        self.sudo(False).check_access("read")
        # sudo: system activity lookup scoped to the locked record.
        return self.env["mail.activity"].sudo().search([("res_id", "=", rec.id)])

    def good_docstring_sudo(self):
        """Run under sudo because the sync bot has no direct ACL on mail.activity."""
        return self.env["mail.activity"].sudo().search([("res_id", "=", self.id)])

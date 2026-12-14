#!/usr/bin/env python3
"""Unit tests and pass/fail fixtures for check_sudo_explained.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import check_sudo_explained  # noqa: E402

FAIL_FIXTURE = """
class DemoModel:
    def bad_sudo_search(self, rec):
        return self.env["mail.activity"].sudo().search([("res_id", "=", rec.id)])

    def bad_sudo_write(self):
        self.sudo().write({"state": "done"})
"""

PASS_FIXTURE = """
class DemoModel:
    def good_privilege_drop(self):
        self.sudo(False).check_access("read")

    def good_inline_comment(self):
        return self.env["ir.config_parameter"].sudo().get_param("web.base.url")  # system parameter lookup

    def good_preceding_comment(self):
        # Webhook runs unauthenticated; scope is restricted to store.company_id below.
        return self.sudo().with_company(self.company_id)

    def good_docstring_sudo(self):
        \"\"\"Run under sudo because the sync bot has no direct ACL on mail.activity.\"\"\"
        return self.env["mail.activity"].sudo().search([("res_id", "=", self.id)])
"""


class TestCheckSudoExplained(unittest.TestCase):
    def test_fail_and_pass_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)

            bad_file = mod_dir / "bad.py"
            bad_file.write_text(FAIL_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(bad_file)]), 1)

            good_file = mod_dir / "good.py"
            good_file.write_text(PASS_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(good_file)]), 0)

    def test_ratchet_baseline_allows_existing_and_blocks_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)
            target = mod_dir / "escrow.py"
            target.write_text(FAIL_FIXTURE, encoding="utf-8")

            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps({"version": 1, "counts": {"omni_demo/models/escrow.py::orm-sudo-unexplained": 2}}),
                encoding="utf-8",
            )
            self.assertEqual(
                check_sudo_explained.main(["--repo", str(root), "--baseline", str(baseline)]),
                0,
            )

            # Adding one more unexplained .sudo() must fail
            target.write_text(
                FAIL_FIXTURE + "\n    def extra(self):\n        return self.sudo().unlink()\n",
                encoding="utf-8",
            )
            self.assertEqual(
                check_sudo_explained.main(["--repo", str(root), "--baseline", str(baseline)]),
                1,
            )


if __name__ == "__main__":
    unittest.main()

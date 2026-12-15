#!/usr/bin/env python3
"""Unit tests and pass/fail fixtures for check_sudo_explained.py."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = SCRIPTS_DIR / "fixtures"
sys.path.insert(0, str(SCRIPTS_DIR))

import check_sudo_explained  # noqa: E402

FAIL_FIXTURE = (FIXTURES_DIR / "sudo_fail.py").read_text(encoding="utf-8")
PASS_FIXTURE = (FIXTURES_DIR / "sudo_pass.py").read_text(encoding="utf-8")

UNRELATED_COMMENT_FIXTURE = """
class DemoModel:
    def bad_unrelated_comment(self, rec):
        # rename this helper later
        return self.env["mail.activity"].sudo().search([("res_id", "=", rec.id)])

    def bad_inert_marker(self):
        return self.sudo().write({"state": "done"})  # noqa: E501
"""

MULTI_SUDO_DOCSTRING_FIXTURE = """
class DemoModel:
    def multi_sudo(self):
        \"\"\"Run under sudo because the sync bot has no direct ACL on mail.activity.\"\"\"
        self.env["mail.activity"].sudo().search([])
        return self.env["res.partner"].sudo().browse(1)
"""

MULTILINE_PASS_FIXTURE = """
class DemoModel:
    def good_multiline(self, rec):
        return (
            self.env["mail.activity"]
            .sudo()  # sync bot has no direct ACL on mail.activity
            .search([("res_id", "=", rec.id)])
        )
"""

MULTILINE_FAIL_FIXTURE = """
class DemoModel:
    def bad_multiline(self, rec):
        return (
            self.env["mail.activity"]
            .sudo()
            .search([("res_id", "=", rec.id)])  # rename search later
        )
"""


class TestCheckSudoExplained(unittest.TestCase):
    def test_fail_and_pass_fixture_files(self) -> None:
        """Replay fixtures themselves must exit 1/0 when placed in a scanned tree."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)

            bad_file = mod_dir / "sudo_fail.py"
            bad_file.write_text(FAIL_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(bad_file)]), 1)

            good_file = mod_dir / "sudo_pass.py"
            good_file.write_text(PASS_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(good_file)]), 0)

            # Explicit paths under .github/scripts/fixtures must also be scannable.
            fixtures_root = root / ".github" / "scripts" / "fixtures"
            fixtures_root.mkdir(parents=True)
            shutil.copy(FIXTURES_DIR / "sudo_fail.py", fixtures_root / "sudo_fail.py")
            shutil.copy(FIXTURES_DIR / "sudo_pass.py", fixtures_root / "sudo_pass.py")
            self.assertEqual(
                check_sudo_explained.main(["--repo", str(root), str(fixtures_root / "sudo_fail.py")]),
                1,
            )
            self.assertEqual(
                check_sudo_explained.main(["--repo", str(root), str(fixtures_root / "sudo_pass.py")]),
                0,
            )

    def test_unrelated_comment_is_not_a_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "omni_demo" / "models" / "bad.py"
            target.parent.mkdir(parents=True)
            target.write_text(UNRELATED_COMMENT_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(target)]), 1)

    def test_docstring_does_not_cover_later_sudo_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "omni_demo" / "models" / "multi.py"
            target.parent.mkdir(parents=True)
            target.write_text(MULTI_SUDO_DOCSTRING_FIXTURE, encoding="utf-8")
            findings = check_sudo_explained.scan_paths(root, [str(target)])
            self.assertEqual(len(findings), 1, findings)
            self.assertIn("res.partner", Path(target).read_text(encoding="utf-8"))

    def test_multiline_sudo_comment_on_call_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)

            good = mod_dir / "good_multi.py"
            good.write_text(MULTILINE_PASS_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(good)]), 0)

            bad = mod_dir / "bad_multi.py"
            bad.write_text(MULTILINE_FAIL_FIXTURE, encoding="utf-8")
            self.assertEqual(check_sudo_explained.main(["--repo", str(root), str(bad)]), 1)

    def test_ratchet_baseline_allows_existing_and_blocks_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)
            target = mod_dir / "escrow.py"
            target.write_text(FAIL_FIXTURE, encoding="utf-8")

            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps({"version": 1, "counts": {"omni_demo/models/escrow.py::orm-sudo-unexplained": 1}}),
                encoding="utf-8",
            )
            self.assertEqual(
                check_sudo_explained.main(["--repo", str(root), "--baseline", str(baseline)]),
                0,
            )

            # Adding one more unexplained .sudo() must fail (net-increase ratchet).
            target.write_text(
                FAIL_FIXTURE + "\n    def extra(self):\n        return self.sudo().unlink()\n",
                encoding="utf-8",
            )
            self.assertEqual(
                check_sudo_explained.main(["--repo", str(root), "--baseline", str(baseline)]),
                1,
            )

    def test_business_comment_is_not_a_privilege_reason(self) -> None:
        """Plain business comments mentioning billing/accountant/internal must not pass."""
        src = (
            "class DemoModel:\n"
            "    def bad_billing_comment(self, moves):\n"
            "        # Recalculate billing totals\n"
            "        return moves.sudo().mapped('amount_total')\n"
            "\n"
            "    def bad_internal_comment(self, rec):\n"
            "        # Update internal counter\n"
            "        return rec.sudo().write({'count': 1})\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "omni_demo" / "models" / "biz.py"
            target.parent.mkdir(parents=True)
            target.write_text(src, encoding="utf-8")
            findings = check_sudo_explained.scan_paths(root, [str(target)])
            self.assertEqual(len(findings), 2, findings)

    def test_same_statement_distinct_receivers_require_separate_reasons(self) -> None:
        """One comment on a statement must not cover two different recordsets."""
        same_line = (
            "class DemoModel:\n"
            "    def bad_same_line(self, moves, partners):\n"
            "        # Moves require sudo to bypass read ACL after company check.\n"
            "        return moves.sudo().amount_total + partners.sudo().credit\n"
        )
        multiline = (
            "class DemoModel:\n"
            "    def bad_multiline_tuple(self, moves, partners):\n"
            "        return (\n"
            "            # Moves require sudo to bypass read ACL after company check.\n"
            "            moves.sudo().search([]),\n"
            "            partners.sudo().search([]),\n"
            "        )\n"
        )
        same_receiver = (
            "class DemoModel:\n"
            "    def good_same_receiver(self, moves):\n"
            "        # Moves require sudo to bypass read ACL after company check.\n"
            "        return moves.sudo().amount_total or moves.sudo().amount_untaxed\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)

            f1 = mod_dir / "same_line.py"
            f1.write_text(same_line, encoding="utf-8")
            self.assertEqual(len(check_sudo_explained.scan_paths(root, [str(f1)])), 2)

            f2 = mod_dir / "multi_tuple.py"
            f2.write_text(multiline, encoding="utf-8")
            findings = check_sudo_explained.scan_paths(root, [str(f2)])
            self.assertEqual(len(findings), 1, findings)
            self.assertEqual(findings[0][1], 6)

            f3 = mod_dir / "same_receiver.py"
            f3.write_text(same_receiver, encoding="utf-8")
            self.assertEqual(check_sudo_explained.scan_paths(root, [str(f3)]), [])

    def test_docstring_does_not_cover_compound_if_else_branches(self) -> None:
        """A function docstring must not cover .sudo() inside compound if/else branches."""
        src = (
            "class DemoModel:\n"
            "    def branch_sudo(self, flag, moves, partners):\n"
            '        """Read moves under sudo after ACL check."""\n'
            "        if flag:\n"
            "            # Moves require sudo after company check.\n"
            "            return moves.sudo().mapped('id')\n"
            "        else:\n"
            "            return partners.sudo().mapped('id')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "omni_demo" / "models" / "branch.py"
            target.parent.mkdir(parents=True)
            target.write_text(src, encoding="utf-8")
            findings = check_sudo_explained.scan_paths(root, [str(target)])
            self.assertEqual(len(findings), 1, findings)
            self.assertEqual(findings[0][1], 8)


if __name__ == "__main__":
    unittest.main()

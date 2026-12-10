#!/usr/bin/env python3
"""Unit tests and pass/fail fixtures for check_orm_loop_search.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import check_orm_loop_search  # noqa: E402

FAIL_FIXTURE = """
class DemoModel:
    def bad_loop(self, items):
        for item in items:
            self.env["omni.external.mapping"].search([("code", "=", item)])

    def bad_comprehension(self, items):
        return [self.env["product.product"].search_count([("default_code", "=", x)]) for x in items]
"""

PASS_FIXTURE = """
import re

class DemoModel:
    def good_batched(self, items):
        rows = self.env["omni.external.mapping"].search_read(
            [("code", "in", items)], ["code", "res_id"], load=""
        )
        by_code = {r["code"]: r["res_id"] for r in rows}
        return [by_code.get(item) for item in items if re.search(r"^[A-Z0-9]+$", item)]
"""


class TestCheckOrmLoopSearch(unittest.TestCase):
    def test_fail_and_pass_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)

            bad_file = mod_dir / "bad.py"
            bad_file.write_text(FAIL_FIXTURE, encoding="utf-8")
            self.assertEqual(check_orm_loop_search.main(["--repo", str(root), str(bad_file)]), 1)

            good_file = mod_dir / "good.py"
            good_file.write_text(PASS_FIXTURE, encoding="utf-8")
            self.assertEqual(check_orm_loop_search.main(["--repo", str(root), str(good_file)]), 0)

    def test_ratchet_baseline_allows_existing_and_blocks_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "omni_demo" / "models"
            mod_dir.mkdir(parents=True)
            target = mod_dir / "stock.py"
            target.write_text(FAIL_FIXTURE, encoding="utf-8")

            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps({"version": 1, "counts": {"omni_demo/models/stock.py::orm-n-plus-one": 2}}),
                encoding="utf-8",
            )
            self.assertEqual(
                check_orm_loop_search.main(["--repo", str(root), "--baseline", str(baseline)]),
                0,
            )

            # Adding one more loop search must fail
            target.write_text(
                FAIL_FIXTURE + "\n    def extra(self, xs):"
                               "\n        while self.env['x'].search([]):\n            break\n",
                encoding="utf-8",
            )
            self.assertEqual(
                check_orm_loop_search.main(["--repo", str(root), "--baseline", str(baseline)]),
                1,
            )


if __name__ == "__main__":
    unittest.main()

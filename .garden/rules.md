# Odoo Gardener Rules

| Rule | Enforced by | Evidence | Last verified |
|---|---|---|---|
| `orm-n-plus-one` | `.github/scripts/check_orm_loop_search.py` + `.garden/baseline.json` (`13` baseline across `8` files); fixtures in `.github/scripts/test_check_orm_loop_search.py` | `replay.py` `PROVEN` at `7c40bce^` (`d24c8aad1ba9`, caught `omni_core/models/omni_store_inventory.py` regression) | `2026-12-10` |
| `orm-sudo-unexplained` | `.github/scripts/check_sudo_explained.py` + `.garden/baseline.json` (`123` baseline across `31` files; per-file net-increase ratchet) + `.pre-commit-config.yaml`; fixtures in `.github/scripts/fixtures/sudo_{fail,pass}.py` & `.github/scripts/test_check_sudo_explained.py` | `replay.py` `FIXTURE_VERIFIED` (`sudo_fail.py` exit `1`, `sudo_pass.py` exit `0`, current repo exit `0`) | `2026-12-15` |

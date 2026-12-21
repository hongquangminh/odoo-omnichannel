# Odoo Gardener Rules

| Rule | Enforced by | Evidence | Last verified |
|---|---|---|---|
| `orm-n-plus-one` | `.github/scripts/check_orm_loop_search.py` + `.garden/baseline.json` (`13` baseline across `8` files); fixtures in `.github/scripts/test_check_orm_loop_search.py` | `replay.py` `PROVEN` at `7c40bce^` (`d24c8aad1ba9`, caught `omni_core/models/omni_store_inventory.py` regression) | `2026-12-10` |
| `orm-sudo-unexplained` | `.github/scripts/check_sudo_explained.py` + `.garden/baseline.json` (`123` baseline across `31` files; per-file net-increase ratchet) + `.pre-commit-config.yaml`; fixtures in `.github/scripts/fixtures/sudo_{fail,pass}.py` & `.github/scripts/test_check_sudo_explained.py` | `replay.py` `FIXTURE_VERIFIED` (`sudo_fail.py` exit `1`, `sudo_pass.py` exit `0`, current repo exit `0`) | `2026-12-15` |
| `no-legacy-odoo-gettext` | `.github/scripts/check_odoo20_gettext.py` + `.pre-commit-config.yaml`; fixtures in `.github/scripts/fixtures/gettext_{fail,pass}.py` & `.github/scripts/test_check_odoo20_gettext.py` | `replay.py` `PROVEN` at `7e29897` (caught 4 legacy files) & `FIXTURE_VERIFIED` | `2026-12-21` |
| `no-cr-execute-fstring` | `.github/scripts/check_sql_fstring.py` + `.pre-commit-config.yaml`; fixtures in `.github/scripts/fixtures/sql_fstring_{fail,pass}.py` & `.github/scripts/test_check_sql_fstring.py` | `replay.py` `PROVEN` at `7e29897` (caught 4 call sites across 3 files) & `FIXTURE_VERIFIED` | `2026-12-21` |
| `compat-ee-depends` / `arch-core-no-connector-depends` | `.github/scripts/check_manifest.py` + `.pre-commit-config.yaml` (existing `odoo-manifest` hook); tests in `.github/scripts/test_check_manifest.py` | `replay.py` `FIXTURE_VERIFIED` | `2026-12-21` |

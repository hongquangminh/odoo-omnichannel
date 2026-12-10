# Odoo Gardener Rules

| Rule | Enforced by | Evidence | Last verified |
|---|---|---|---|
| `orm-n-plus-one` | `.github/scripts/check_orm_loop_search.py` + `.garden/baseline.json` (`13` baseline across `8` files); fixtures in `.github/scripts/test_check_orm_loop_search.py` | `replay.py` `PROVEN` at `7c40bce^` (`d24c8aad1ba9`, caught `omni_core/models/omni_store_inventory.py` regression) | `2026-12-10` |

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Quy ước làm việc (ladder, merge gate, GATE-01 quét dữ liệu thật, ngôn ngữ nguồn/i18n, Conventional Commits, checklist review) nằm trong [AGENTS.md](AGENTS.md). Đọc và làm theo trước khi sửa code. README.md chứa hướng dẫn vận hành (phân quyền, cron, webhook, queue); `docs/GUARANTEES.md` liệt kê bảo đảm nghiệp vụ kèm test chứng minh.

@AGENTS.md

## Lệnh thường dùng

Repo là thư mục addons Odoo 20 nằm trong stack Docker Compose ở `~/Workspaces/odoo/20.0` (mount `extra-addons` thành `/mnt/extra-addons`). Chạy mọi lệnh Odoo/lint từ thư mục đó, **trong container `odoo`** (host không có flake8, pylint host báo import-error vì không import được `odoo`).

```bash
cd ~/Workspaces/odoo/20.0 && docker compose up -d

# Test: luôn trên DB mới. Chạy một lớp / một method bằng /module:Class.method
docker compose exec -T db dropdb -U odoo --if-exists --force omni_test
docker compose exec -T odoo odoo -c /etc/odoo/odoo.conf -d omni_test \
  -i omni_core --test-enable --test-tags /omni_core:TestOmniCoreInstall.test_queue_job_available \
  --without-demo=True --stop-after-init --workers=0 --http-port=8079
# Bộ đầy đủ 9 module: xem README.md mục "Môi trường & Lệnh test" (hoặc OMNI_ALL_MODULES trong ci.yml)

# Lint (trong container)
docker compose exec -T -w /mnt/extra-addons/odoo-omnichannel odoo sh -c \
  'flake8 . && pylint --rcfile=.pylintrc omni_core omni_shopee omni_shopee_return omni_shopee_payment omni_mrp omni_shopee_return_mrp omni_shopee_invoice omni_shopee_wallet omni_shopee_report'
```

Các kiểm tra "garden" và công cụ CI là script Python thuần, chạy được trên host từ gốc repo (mỗi script có `test_*.py` đi kèm; CI chạy cả hai):

```bash
python3 .github/scripts/check_orm_loop_search.py --baseline .garden/baseline.json
python3 .github/scripts/check_sudo_explained.py --baseline .garden/baseline.json
python3 .github/scripts/check_odoo20_gettext.py     # cấm `from odoo import _`
python3 .github/scripts/check_sql_fstring.py        # cấm f-string trong cr.execute
python3 .github/scripts/check_guarantee_refs.py     # mọi file.py::Class::method trong GUARANTEES.md phải tồn tại
python3 .github/scripts/check_i18n.py
```

Các hook pre-commit (`.pre-commit-config.yaml`) chạy lại đúng các ratchet này, nên thêm `.sudo()` không giải thích, search trong vòng lặp, hay `cr.execute` f-string sẽ bị chặn nếu vượt baseline `.garden/baseline.json`. Giảm baseline là được; không nâng baseline để lách. Quy tắc và bằng chứng: `.garden/rules.md`.

## Kiến trúc

Odoo 20 Community + OCA `queue_job`; 9 module `omni_*`, một "lát" (slice) mỗi nhóm. Đồ thị phụ thuộc:

```
omni_core ─┬─ omni_shopee ── omni_shopee_return ── omni_shopee_payment ─┬─ omni_shopee_wallet
           │                                                            └─ omni_shopee_invoice
           └─ omni_mrp
omni_shopee_return_mrp  = cầu nối auto_install (omni_shopee_payment + omni_mrp)
omni_shopee_report      = omni_shopee_payment + omni_shopee_return + omni_shopee_wallet
```

- **`omni_core` là khung trung lập kênh, không được biết tới Shopee.** `check_manifest.py` ép: không `depends` module Enterprise, và core không phụ thuộc connector. Mở rộng core dùng field/hook của model chuẩn (`sale.order`, `stock.picking`, `stock.quant`...) với tiền tố `omni_` để chung sống với `sale_shopee` (Enterprise, tuỳ chọn, chỉ tương tác qua `'shopee.shop' in self.env`).
- **Adapter pattern.** `omni_core/adapter.py::OmniAdapter` là hợp đồng mà connector (`omni_shopee`) hiện thực: `receive_orders`, `parse_order`, `export_inventory`... Đơn của mọi kênh được chuẩn hoá theo `omni_core/ORDER_CONTRACT.md` rồi `omni.store._omni_create_order_from_input` dựng `sale.order`. Thêm kênh mới (TikTok/Lazada) = thêm adapter, không sửa core.
- **Luồng nhập đơn:** cron/webhook → `omni.input.record` (lưu dữ liệu thô) → `omni.order.state` (xử lý theo trạng thái: tạo/post hoá đơn, giao hàng) → `sale.order`; ánh xạ ngoài qua `omni.external.mapping`. Mọi việc nền chạy qua `queue_job` (channel `root.shopee`) **dưới quyền user bấm nút hoặc user của cron** (xem mục Phân quyền README), nên một số cron bị chặn có chủ đích khi `env.su=True`.
- **Webhook:** `omni_core/controllers` (`WebhookBaseController`) + `omni_shopee/controllers`; `auth="public"`, HMAC trên raw bytes, 401 đồng nhất, giới hạn body 1 MiB. Chi tiết trong `docs/WEBHOOK_REVIEW_B6.md`; đừng nới lỏng thứ tự "xác thực trước khi parse JSON".
- **Chuỗi tài chính Shopee:** `omni_shopee_return` (đơn hoàn) → `omni_shopee_payment` (escrow, credit note) → `omni_shopee_wallet` (sổ ví, ghi sổ từng giao dịch vào chứng từ của payment) và `omni_shopee_invoice` (tất toán hoá đơn phí) → `omni_shopee_report` (lãi lỗ). Module sau ghi vào chứng từ của module trước, không ngược lại.
- **Đẩy tồn một đường duy nhất:** `omni_core` ghi sổ `omni.inventory.change`/`omni.inventory.queue`, cron toàn cục `ir_cron_omni_inventory_dispatch` gửi; nút/cron từng shop chỉ xếp việc. `omni_mrp` đưa kit (BoM `phantom`) vào tính tồn; `omni_shopee_return_mrp` chặn credit note khi nhận thiếu thành phần.

## Điều dễ vấp khi sửa

- **Cổng số test:** `.github/min_tests.json` là sàn số test thực chạy mỗi module (Odoo 20 đếm cả `setUpClass`/`tearDownClass`). Thêm/xoá test làm đổi số → không sửa tay file này (xem AGENTS.md); CI tách shard theo `ci_test_weights.json`.
- **Bảo đảm ↔ test:** đổi tên/xoá test được `docs/GUARANTEES.md` trích dẫn sẽ làm `check_guarantee_refs.py` đỏ; sửa tài liệu cùng lúc. Sửa `docs/GUARANTEES.md` khiến CI không được coi là docs-only.
- **Nâng cấp:** `migrations/` của từng module và các job `Upgrade (legacy inventory jobs)` trong CI kiểm đường nâng cấp; đổi dữ liệu persisted cần script migration + bump version trong `__manifest__.py` (`20.0.x.y.z`, author `Minh Hong`, license `OPL-1`).
- **Test dùng `@tagged('post_install', '-at_install')`**; chọn test theo tag `/<module>`.
- Chuỗi dịch: nguồn tiếng Anh, `self.env._()`; sau khi đổi phải xuất lại `i18n/<module>.pot` và cập nhật `vi.po` (chi tiết trong AGENTS.md).

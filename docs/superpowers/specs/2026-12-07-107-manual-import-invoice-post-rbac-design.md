# Spec #107 (`UAT-20261207-03`): Xử lý quyền vào sổ hóa đơn khi bấm `Nhập đơn ngay`

- **Mã UAT:** `UAT-20261207-03` (Đợt 3)
- **Issue:** `#107`
- **Module liên quan:** `omni_core` (`models/sale_order_state.py`, `models/omni_store_receive.py`), `omni_shopee` (`models/omni_store_import_run.py`)
- **Mức độ:** Major
- **Trạng thái:** **Đã duyệt — Minh Hong 07/12/2026** (Chốt **Phương án (c)** theo kết luận của **SA**; đã mở follow-up `#114` để thay `superuser`)
- **Người lập:** Omni-FC (07/12/2026)

---

## 1. Bối cảnh & Bằng chứng UAT

### 1.1. Hiện tượng trên `omni_uat` (`db7be85`)
- Khi user `uat_omni_mgr` (có quyền `Omnichannel / Administrator` + `Sales / Administrator` + `Inventory / Administrator`, **không** có quyền Kế toán / `Invoicing`) bấm nút **Nhập đơn ngay** (`action_omni_import_orders_now`):
  - Bước `confirm_order`, `validate_picking`, `create_invoice` đều chạy thành công (tạo **76 hóa đơn** bán hàng ở trạng thái `draft`).
  - Bước `validate_invoice` (`omni_core/models/sale_order_state.py:247`: `draft_invoices.with_company(self.company_id).action_post()`) thất bại với `omni_state_error = "You don't have the access rights to post an invoice."`, để lại toàn bộ 76 hóa đơn ở `draft`.
- Trong khi đó, luồng **webhook** và **cron định kỳ** (`receive_orders_cron_id` dùng `base.user_root` — `omni_store_receive.py:128`) chạy với quyền hệ thống nên `action_post()` thành công bình thường.
- **Hệ quả nghiệp vụ:** Lát 2 (`omni_shopee_payment` — Escrow Settlement) yêu cầu hóa đơn bán hàng phải ở trạng thái **`posted`** mới đối trừ được công nợ `131`; hóa đơn kẹt `draft` khiến hàng loạt Escrow rơi vào `to_review`.

### 1.2. Nguyên nhân gốc trong code
- `omni_core/models/omni_store_receive.py:290-303`: `action_omni_import_orders_now()` chỉ `check_access("read")` và gọi `self._omni_receive_orders_start()`.
- `omni_store_receive.py:160`: `run.with_company(self.company_id).with_delay(...)._omni_import_run_page(1)` — `queue_job` kế thừa `self.env.uid` của user đang bấm nút (`uat_omni_mgr`).
- `omni_core/models/sale_order_state.py:244-252`: `_omni_step_validate_invoice()` gọi `draft_invoices.with_company(self.company_id).action_post()` trực tiếp bằng `env.user` hiện tại của job mà không chuyển ngữ cảnh quyền.

---

## 2. Phân tích phương án

| Phương án | Mô tả | Ưu điểm | Nhược điểm / Rủi ro |
|---|---|---|---|
| **(a) Chạy `action_post()` trong `_omni_step_validate_invoice()` bằng user/context phù hợp** | Trong `sale_order_state.py:247`, chỉ riêng bước tự động `validate_invoice` (khi `omni.order.state.validate_invoice = True`) thực thi `action_post()` dưới quyền hệ thống/sync user (ví dụ `.sudo()` kèm company context hoặc `with_user(cron_user)`), đồng thời ghi chatter log user nào đã kích hoạt import. | Trải nghiệm liền mạch: user vận hành (`uat_omni_mgr`) bấm `Nhập đơn ngay` cho kết quả **đồng nhất 100%** với cron/webhook; không cần cấp quyền Kế toán (tránh lộ menu/chức năng sửa bút toán, vào sổ thủ công cho vận hành). | Nếu dùng `.sudo()` không kiểm soát, bỏ qua cơ chế kiểm tra quyền chuẩn của Odoo trên `account.move`; cần thiết kế audit trail rõ ràng. |
| **(b) Cảnh báo / chặn trước khi bấm `Nhập đơn ngay` nếu user thiếu quyền post hóa đơn** | Kiểm tra `self.env.user.has_group('account.group_account_invoice')` (khi store có state `validate_invoice=True`), nếu thiếu thì báo `UserError` hoặc hiện cảnh báo xác nhận. | Không làm thay đổi quyền `action_post()`, đảm bảo chỉ kế toán mới kích hoạt được việc post hóa đơn. | **Phá vỡ phân vai vận hành**: người vận hành/CSKH/Ops thường xuyên cần bấm `Nhập đơn ngay` để kéo đơn gấp khi webhook trễ, không hợp lý nếu bắt buộc phải có quyền Kế toán mới được kéo đơn (hoặc phải nhờ kế toán bấm hộ). |
| **(c) Đẩy import thủ công (`action_omni_import_orders_now`) vào queue chạy bằng `sync_user` / `cron_user` (Đề xuất)** | Khi `action_omni_import_orders_now()` xếp job `_omni_import_run_page(1)`, gọi `.with_user(sync_user)` (chính là `receive_orders_cron_id.user_id` hoặc user hệ thống chuyên trách đồng bộ của Store), và lưu `triggered_by_uid` vào `omni.import.run` để truy vết ai đã bấm nút. | **Nhất quán tuyệt đối về kiến trúc**: cả Cron định kỳ, Webhook và `Nhập đơn ngay` đều chạy cùng 1 `sync_user` (không phân mảnh hành vi giữa kéo tay và kéo tự động, kể cả khi sau này có bước tạo SP/vị trí/picking/invoice); không cần lạm dụng `.sudo()` rải rác trong `sale_order_state.py`. | Cần đảm bảo `action_omni_import_orders_now()` vẫn `check_access('read')` / quyền Omnichannel trên user thật trước khi chuyển `with_user(sync_user)` vào queue; cần hiển thị rõ người bấm nút trên `omni.import.run`. |
| **(d) Tách riêng: `Nhập đơn ngay` chỉ tạo `draft`, Cron/Kế toán post sau** | Không post hóa đơn trong luồng `Nhập đơn ngay`, giao cho kế toán post tay hoặc 1 cron riêng post. | Tách bạch tuyệt đối vận hành và kế toán. | Tạo độ trễ cho Lát 2 Escrow (cần hóa đơn `posted` ngay); phát sinh thêm cron/bước thừa cho 100% đơn bình thường vốn đã được duyệt tự động hóa qua `omni.order.state`. |

---

## 3. Đề xuất & Hệ quả kiểm soát nội bộ (Internal Control)

### 3.1. Đề xuất của Omni-FC
Chọn **Phương án (c)** (đẩy job từ `action_omni_import_orders_now` chạy dưới `sync_user` của Store, tương tự `receive_orders_cron_id.user_id`, có ghi nhận người kích hoạt trên `omni.import.run`).
- *Phương án dự phòng nếu SA muốn thu hẹp phạm vi quyền:* **Phương án (a)** kết hợp ghi chatter trên `sale.order` / `account.move` khi `validate_invoice` chạy bằng quyền hệ thống.

### 3.2. Hệ quả kiểm soát nội bộ (Ai chịu trách nhiệm hóa đơn được post?)
1. **Cơ chế chịu trách nhiệm:** Hóa đơn bán hàng sàn TMĐT được post tự động dựa trên **cấu hình quy trình chuẩn (`omni.order.state.validate_invoice = True`)** đã được Quản lý dự án/Kế toán trưởng thiết lập từ trước trên Store, **không phải** quyết định kế toán tùy ý của người bấm `Nhập đơn ngay`.
2. **Tách bạch nhiệm vụ (Segregation of Duties — SoD):**
   - Việc chạy `action_omni_import_orders_now` bằng `sync_user` giúp **không cần cấp quyền `Invoicing / Billing` cho nhân viên vận hành (`uat_omni_mgr`)** — giữ nguyên nguyên tắc nhân viên vận hành không thể vào sửa sổ cái, hủy bút toán hay post hóa đơn thủ công ngoài luồng TMĐT.
3. **Truy vết kiểm toán (Audit Trail):**
   - `omni.import.run` ghi nhận `create_uid` / trường `triggered_by_id` là **user thật đã bấm nút** (ví dụ `uat_omni_mgr`), còn `account.move` ghi nhận `create_uid` / `write_uid` là **`sync_user`** (tài khoản đồng bộ tự động của hệ thống), giúp phân biệt rạch ròi với hóa đơn do kế toán lập/duyệt tay.
   - Các hóa đơn có cờ cảnh báo thuế (`omni_tax_review_needed = True` — liên quan Spec #104) hoặc lỗi quy trình sẽ giữ trạng thái kiểm tra theo quy định của kế toán.

### 3.3. Quyết định chốt & Ràng buộc SA (Đã duyệt — Minh Hong 07/12/2026)
- **Phương án chốt:** **Phương án (c)** — khi bấm **Nhập đơn ngay** (`action_omni_import_orders_now()`), hệ thống kiểm tra quyền trên **user thật** trước, lưu `triggered_by_id` trên `omni.import.run`, rồi đẩy job chạy dưới `store.receive_orders_cron_id.user_id`.
- **Ràng buộc SA bắt buộc:**
  - Không hardcode `superuser` (`base.user_root`) trong code xử lý; luôn lấy từ `store.receive_orders_cron_id.user_id`.
  - Bắt buộc kiểm tra quyền user thật (`check_access('read')` / quyền Omnichannel, chặn user ngoài `omni_core.group_omni_user`) trước khi enqueue job.
  - Lưu vết `triggered_by_id` trên `omni.import.run` để giữ audit trail đầy đủ.
- **Follow-up `#114`:** Đã tách issue `#114` để thay thế `superuser` trên cron bằng user kỹ thuật giới hạn quyền (không chặn PR `#107`).

---

## 4. Tiêu chí nghiệm thu (Acceptance Criteria)

- **AC-107.1 (User không có quyền Kế toán bấm `Nhập đơn ngay`):** User có quyền `Omnichannel / User` hoặc `Omnichannel / Administrator` (không có quyền `account.group_account_invoice` / `Invoicing`) bấm **Nhập đơn ngay** trên Store có state `validate_invoice = True` phải tạo và **post thành công** hóa đơn (`state = 'posted'`), `omni_state_error = False`.
- **AC-107.2 (Bảo toàn phân quyền SoD):** User vận hành nói trên vẫn **bị chặn `AccessError`** nếu mở trực tiếp một hóa đơn `draft` trên màn hình Accounting/Invoicing và bấm nút `Confirm` (`action_post`) thủ công.
- **AC-107.3 (Truy vết kiểm toán):** `omni.import.run` lưu lại được đúng user thật đã bấm `Nhập đơn ngay` (`triggered_by_id` / `create_uid`), và `account.move` thể hiện rõ được post bởi luồng đồng bộ hệ thống (`sync_user`).
- **AC-107.4 (Chặn user ngoài Omnichannel):** User không thuộc `omni_core.group_omni_user` (ví dụ `uat_ops` hoặc `uat_accountant` thuần) gọi `action_omni_import_orders_now()` vẫn bị chặn `AccessError`.

---

## 5. Ca kiểm thử cho QA

| Mã TC | Kịch bản | Điều kiện / Đầu vào | Kết quả mong đợi |
|---|---|---|---|
| **TC-107-01** | `uat_omni_mgr` (không quyền Kế toán) bấm `Nhập đơn ngay` | Store bật `is_order_import_enabled=True`, state đích có `create_invoice=True, validate_invoice=True`; có đơn mới trên sàn | Job hoàn tất không `omni_state_error`; hóa đơn sinh ra ở trạng thái `posted`; Lát 2 Escrow đối trừ được `131`. |
| **TC-107-02** | Kiểm tra SoD: `uat_omni_mgr` thử post tay hóa đơn `draft` | `uat_omni_mgr` mở 1 `account.move` ở `draft` và gọi `action_post()` | Bị chặn `AccessError` (quyền kế toán thủ công không bị nới). |
| **TC-107-03** | Kiểm tra audit trail trên `omni.import.run` | `uat_omni_mgr` bấm `Nhập đơn ngay` | `omni.import.run` ghi nhận người kích hoạt là `uat_omni_mgr`, job thực thi dưới `sync_user`. |
| **TC-107-04** | User không có quyền Omnichannel bấm `Nhập đơn ngay` | `uat_accountant` (không `group_omni_user`) gọi `action_omni_import_orders_now()` | Bị chặn `AccessError`. |
| **TC-107-05** | Hồi quy luồng Webhook & Cron | Đơn mới về qua Webhook / Cron định kỳ | Vẫn tạo và post hóa đơn bình thường, không trùng job hoặc lỗi company context. |

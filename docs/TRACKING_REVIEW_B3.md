# B3 / issue #10: dependency tracking thuộc core

Kiểm chứng ngày 16/11/2026 với Odoo 20 trong stack Docker của dự án.

- DB sạch `omni_b_core_probe_20261116`, chỉ yêu cầu cài `omni_core` trước khi thay dependency:
  `omni_core=installed`, `omni_shopee=uninstalled`, `mail_tracking=uninstalled`.
- Tạo cửa hàng, chạy callback precommit, đổi tên, chạy callback lần nữa rồi đọc
  `mail.tracking.value`: model không có, phát sinh `KeyError`.
- Kiểm tiếp bằng source trước khi thay dependency trên chính DB này: có một `mail.message`
  loại `tracking`, body chứa tên cũ và tên mới. Chatter cơ bản vẫn hoạt động qua `mail`.
- Source Odoo 20 `mail/models/mail_thread.py` dựng body từ `tracking_values`.
  `mail_tracking/models/mail_thread.py` và `mail_message.py` bổ sung dữ liệu audit quan hệ vào
  `mail.tracking.value`.
- Hợp đồng kiểm thử hiện có `TestShipCutoffConfig.test_cutoff_change_is_tracked` đọc model này,
  yêu cầu đúng hai bản ghi audit khi thay cutoff hai lần. Thử bỏ dependency trên DB sạch
  `omni_b_all_final_20261116` làm test này lỗi `KeyError: mail.tracking.value`.

Chốt: giữ chức năng audit hiện có, chuyển `mail_tracking` từ `depends` của `omni_shopee`
sang `omni_core`, nơi khai báo các field tracking dùng chung. Giữ nguyên test audit cutoff.
Test mới `omni_core/tests/test_install.py::TestOmniCoreInstall::test_store_name_change_persists_tracking_values`
kiểm cả chatter và old/new values trong `mail.tracking.value`; CI cài riêng core để kiểm dependency.

Không suy luận rằng chatter mất chỉ vì thiếu bảng audit. Quyết định giữ dependency dựa trên
hợp đồng audit đang được repo kiểm thử và yêu cầu đọc `mail.tracking.value` của issue #10.

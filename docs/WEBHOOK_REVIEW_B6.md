# B6 / issue #13: dừng thay đổi thứ tự xác thực

Đối chiếu ngày 16/11/2026 trên nhánh `chore/dot-2-nhom-b-code-quality`.

Đã đọc commit PR #3 `c23398861177f45e375243b87b6f06c25b04137a`
("authorization-first webhook order, required shop binding, safe malformed input, core signature hook")
và `omni_shopee/tests/test_shopee_webhooks.py`.

Thứ tự hiện tại có chủ ý bảo mật: từ chối Authorization thiếu, rỗng hoặc không phải ASCII trước khi
phân tích JSON và tra cửa hàng; ràng buộc `shop_id` trong payload với cửa hàng; kiểm HMAC qua hook
chung trước khi phản hồi trạng thái hoạt động, xử lý topic hoặc tạo job. Các test
`test_11_app_route_missing_or_unknown_shop_id`, `test_unknown_shop_id_returns_404`,
`test_malformed_input_non_ascii_authorization_401_no_job`,
`test_channel_signature_hook_rejection_no_dispatch` và
`test_inactive_store_valid_signature_200_no_job` thể hiện hợp đồng này.

Theo điều kiện dừng trong brief #13, giữ nguyên mã phản hồi và thứ tự xử lý, không tự thay hợp đồng
404/400/401 hiện có. Dọn helper/alias không dùng ở #11 không đổi thứ tự xác thực.

## Rủi ro còn lại và giới hạn

Authorization có mặt không đồng nghĩa HMAC hợp lệ. Với một header ASCII bất kỳ, người ngoài vẫn có
thể phân biệt shop/store không tồn tại (404) với chữ ký sai (401); các thông báo trước HMAC cũng
chưa đồng nhất. Commit lịch sử giải thích chủ ý kiểm tra header trước, không chứng minh đã loại bỏ
khả năng dò ID. Cần quyết định riêng về thay đổi hợp đồng phản hồi và các test hiện có trước khi
triển khai giải pháp chống dò ID. Issue #13 chưa được coi là đã sửa.

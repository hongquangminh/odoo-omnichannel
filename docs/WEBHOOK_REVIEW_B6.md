# B6 / issue #13: phản hồi xác thực webhook đồng nhất

Ngày 16/11/2026, Minh Hong duyệt sửa issue #13 theo brief Max chuyển cho TC:
webhook luôn xác thực và trả 401 đồng nhất để không dò được `store_id`/`shop_id`.
Quyết định này thay thế điều kiện dừng và hợp đồng 404/400/401 trong bản ghi B6 trước đây.
Nhánh thực hiện: `fix/13-webhook-uniform-401`, nền `71490ab`.

## Hợp đồng mới

Hai đường dẫn POST `/omni/shopee/webhook/<int:store_id>` và `/omni/shopee/webhook`
dùng cùng phản hồi `401`, body `{"error": "Unauthorized"}` và cùng các header do controller tạo cho:

- Store không tồn tại hoặc không phải Shopee; shop không tồn tại, thiếu hoặc không khớp store.
- Authorization thiếu, rỗng, không phải ASCII, sai định dạng hoặc HMAC không hợp lệ.
- Store chưa có push key và cũng không có partner key dự phòng.
- HMAC hợp lệ với khoá store A nhưng payload thuộc store B dùng khoá khác.

Chỉ HMAC hợp lệ với khoá của đúng store và `shop_id` ràng buộc đúng store mới có thể nhận 2xx.
Store inactive vẫn trả 200 nhưng không dispatch; topic/code bị bỏ qua giữ nguyên hành vi.
JSON sai cấu trúc chỉ nhận 400 sau HMAC hợp lệ; body chưa xác thực luôn nhận 401.
Không nới điều kiện dữ liệu event phải là object hoặc kiểm soát topic.

## Thứ tự và giới hạn bảo mật

1. Kiểm Authorization, đọc raw body để tính HMAC; không phân tích JSON trước khi HMAC hợp lệ.
2. Đường dẫn store chỉ kiểm khoá của store được chỉ định. Store thiếu/sai channel/thiếu khoá
   vẫn tính HMAC và gọi `hmac.compare_digest` bằng khoá giả; kết quả khoá giả không bao giờ được chấp nhận.
3. Đường dẫn app chưa biết shop trước xác thực: thử HMAC với mọi store Shopee, không dừng sớm;
   chỉ giữ các store có khoá hợp lệ. Nếu không có store, vẫn kiểm HMAC giả.
4. Sau HMAC, phân tích JSON, tìm shop trong tập store đã xác thực và ràng buộc shop trước dispatch.
   Store dùng chung app key vẫn được ràng buộc theo `shop_id`.
5. Không ghi payload shop, chữ ký hoặc khoá vào log khi từ chối; không trả lại định danh do bên gửi cung cấp.

Các URL ứng viên hiện tại và URL public sau reverse proxy vẫn được hỗ trợ. Mọi URL ứng viên
được so sánh, không thoát sớm khi tìm được chữ ký đúng. Biện pháp này giảm chênh lệch tính HMAC,
không bảo đảm toàn bộ request chạy hằng thời gian: ORM/cache/database và số store vẫn ảnh hưởng.
Chi phí đường dẫn app tăng tuyến tính theo số store và độ dài body; cần đo tải khi triển khai nhiều store.
Header HTTP do Odoo/Werkzeug thêm (thời gian, cookie phiên mới) có thể thay đổi độc lập với kết quả xác thực.

## Kiểm thử và thay đổi hợp đồng cũ

`test_11_app_route_missing_or_unknown_shop_id` và `test_unknown_shop_id_returns_401`
thay kỳ vọng 400/404 bằng 401 theo quyết định trên; các kỳ vọng khác được giữ nguyên.
Test mới kiểm toàn bộ body/header controller, HTTP thật, không parse trước HMAC,
HMAC giả không được chấp nhận, shop khác khoá/chung khoá, và không lộ dữ liệu qua log.
Test âm được chạy trước khi sửa controller và test toàn module được chạy sau sửa trên DB mới.
Số test thực tế, bằng chứng lint và ma trận trước/sau nằm trong báo cáo bàn giao issue #13.

## Đã bỏ qua, chưa kiểm tra, rủi ro còn lại

Không thêm rate limit, chống replay, thay đổi cấu hình nghiệp vụ hoặc thay đổi core dùng chung.
Chưa đo tải thực tế, chênh lệch thời gian qua mạng hoặc gọi Shopee thật.
Không tuyên bố chống dò bằng thời gian tuyệt đối; route app có chi phí theo tổng số store.
Chưa push/PR/deploy; cần QA kiểm độc lập trước khi phát hành.

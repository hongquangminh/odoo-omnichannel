# B6 / issue #13: phản hồi xác thực webhook đồng nhất

Ngày 16/11/2026, Minh Hong duyệt sửa issue #13 theo brief Max chuyển cho TC:
webhook luôn xác thực và trả 401 đồng nhất để không dò được `store_id`/`shop_id`.
Quyết định này thay thế điều kiện dừng và hợp đồng 404/400/401 trong bản ghi B6 trước đây.
Nhánh thực hiện: `fix/13-webhook-uniform-401`, nền `71490ab`.

## Hợp đồng mới

Hai đường dẫn POST `/omni/shopee/webhook/<int:store_id>` và `/omni/shopee/webhook`
giới hạn body **1 MiB (1.048.576 byte)** bằng `max_content_length` của Odoo 20.
Body vượt giới hạn trả **413 trước HMAC/JSON/dispatch**, giống nhau ở app/store có/store lạ.
Body đúng giới hạn vẫn được xử lý theo hợp đồng xác thực. Với body trong giới hạn, hai đường dẫn
dùng cùng phản hồi `401`, body `{"error": "Unauthorized"}` và cùng các header do controller tạo cho:

- Store không tồn tại hoặc không phải Shopee; shop không tồn tại, thiếu hoặc không khớp store.
- Authorization thiếu, rỗng, không phải ASCII, sai định dạng hoặc HMAC không hợp lệ.
- Store chưa có push key và cũng không có partner key dự phòng.
- HMAC hợp lệ với khoá store A nhưng payload thuộc store B dùng khoá khác.

Chỉ HMAC hợp lệ với khoá của đúng store và `shop_id` ràng buộc đúng store mới có thể nhận 2xx.
Store inactive vẫn trả 200 nhưng không dispatch; topic/code bị bỏ qua giữ nguyên hành vi.
JSON sai cấu trúc chỉ nhận 400 sau HMAC hợp lệ.

Cập nhật #142: mọi lỗi xác thực trả 401 đồng nhất. Throttling trả 429 kèm
`Retry-After`. Quyết định throttle không dựa vào `shop_id` do client tự khai hay
kết quả chữ ký. Giới hạn sau xác thực dùng định danh shop từ store đã xác thực.
Xem [hướng dẫn vận hành](DEPLOY_WEBHOOK_OPS.md#giới-hạn-tần-suất-trong-odoo-66-142).
Issue #26 / F3: body không phải UTF-8 hợp lệ cũng nhận 401 đồng nhất, kể cả khi HMAC đúng trên raw bytes.
Không nới điều kiện dữ liệu event phải là object hoặc kiểm soát topic.

## Thứ tự và giới hạn bảo mật

1. Áp giới hạn chống flood theo IP và DB trước khi đọc body hoặc tra store.
2. Kiểm Authorization và tính HMAC trên raw body trước khi phân tích JSON.
3. Đường dẫn store chỉ kiểm khoá của store được chỉ định. Store thiếu/sai channel/thiếu khoá
   vẫn tính HMAC và gọi `hmac.compare_digest` bằng khoá giả. Khoá giả không xác thực được request.
4. Đường dẫn app thử HMAC với mọi store Shopee, không dừng sớm, và chỉ giữ các store có khoá
   hợp lệ. Nếu không có store, vẫn kiểm HMAC giả.
5. Sau HMAC, phân tích JSON, ràng buộc shop với store đã xác thực, rồi kiểm tra quota của shop
   trước dispatch. Store dùng chung app key vẫn được ràng buộc theo `shop_id`.
6. Khi từ chối, giữ payload shop, chữ ký và khoá ngoài log, giữ định danh do bên gửi cung cấp
   ngoài phản hồi.

Các URL ứng viên hiện tại và URL public sau reverse proxy vẫn được hỗ trợ. Mọi URL ứng viên
được so sánh, không thoát sớm khi tìm được chữ ký đúng. Biện pháp này giảm chênh lệch tính HMAC,
không bảo đảm toàn bộ request chạy hằng thời gian: ORM/cache/database và số store vẫn ảnh hưởng.
Đường dẫn app vẫn duyệt mọi store, nhưng bộ nhớ tạm theo request chỉ tính HMAC/compare một lần
cho mỗi cặp khoá/URL và ghép `url.encode('utf-8') + b'|' + raw_body` một lần mỗi URL,
kể cả khi nhiều store dùng chung khoá. Body luôn giữ nguyên bytes từ `request.httprequest.get_data()` khi ký;
không decode/encode lại. Chỉ kiểm UTF-8 nghiêm ngặt sau HMAC hợp lệ, tối đa một lần trong lượt xác thực app,
trước parser JSON; lỗi encoding không ghi payload/exception vào log. Bộ nhớ tạm được xoá trong `finally`, không dùng lại
giữa các request hoặc khi payload/chữ ký thay đổi. Không dừng sớm sau cặp khoá/URL khớp đầu tiên.
Header HTTP do Odoo/Werkzeug thêm (thời gian, cookie phiên mới) có thể thay đổi độc lập với kết quả xác thực.

## Kiểm thử và thay đổi hợp đồng cũ

`test_11_app_route_missing_or_unknown_shop_id` và `test_unknown_shop_id_returns_401`
thay kỳ vọng 400/404 bằng 401 theo quyết định trên; các kỳ vọng khác được giữ nguyên.
Test mới kiểm toàn bộ body/header controller, HTTP thật, không parse trước HMAC,
HMAC giả không được chấp nhận, shop khác khoá/chung khoá, và không lộ dữ liệu qua log.
Test âm được chạy trước khi sửa controller và test toàn module được chạy sau sửa trên DB mới.
Số test thực tế, bằng chứng lint và ma trận trước/sau nằm trong báo cáo bàn giao issue #13.

## Bổ sung sau review SA — F1/F2/F6

- F1: dùng giới hạn native `max_content_length=1024 * 1024` ở cả hai route; không tự viết parser/giới hạn thay Odoo.
  Test HTTP kiểm Content-Length 1 MiB + 1 byte trả 413, cùng body/header ổn định cho app/store có/store lạ,
  kể cả không có Authorization. Test body reader truyền bytes vượt giới hạn thật; cả hai kiểm
  không gọi HMAC/parser/dispatch và không tạo job. Không tiếp tục gửi body sau phản hồi từ chối sớm
  để tránh TCP reset hợp lệ do server chưa đọc hết body.
  Test biên xác nhận 1 MiB có HMAC hợp lệ vẫn được chấp nhận.
- F2: tái dùng kết quả theo cặp khoá/URL trong phạm vi request; test đếm HMAC/compare và kiểm
  cùng đối tượng bytes được dùng lại cho mỗi URL. Giữ hook xác thực kênh và kiểm mọi cặp, không dừng sớm.
- F6: chữ ký app không dùng được cho store và ngược lại; chữ ký store A không dùng được cho store B
  dù chung khoá, và payload có shop khớp store nhận (nên kết quả 401 chứng minh ràng buộc URL).
- F3 (issue #26): ký trực tiếp raw bytes, giữ nguyên dấu phân cách `|` và các URL ứng viên.
  Test HTTP xác nhận tiếng Việt UTF-8 literal vẫn xác thực và dispatch ở cả app/store;
  byte UTF-8 lỗi trả cùng 401/body/header với chữ ký sai, dù ký đúng raw bytes hay ký bản decode-replace cũ,
  không gọi parser/dispatch, không tạo job và không ghi lỗi decode vào log.
  Test HMAC kiểm hai body khác bytes nhưng trùng sau decode-replace tạo thông điệp/chữ ký khác nhau;
  chữ ký theo bản decode-replace không còn khớp. Giữ HMAC giả, kiểm mọi khoá/URL, cache và giới hạn 1 MiB.

## Rủi ro chấp nhận

- Không chống replay trên cùng route: giới hạn của giao thức Shopee hiện tại; luồng xử lý dùng idempotency
  của handler/job hiện có. Replay chéo route bị từ chối do URL nằm trong dữ liệu ký.
- Thời gian không hằng định do ORM/cache/database: chênh lệch thời gian có thể lộ tồn tại `store_id`.
  HMAC giả chỉ giảm chênh lệch, không loại bỏ side channel này.
- Sau giới hạn body, app vẫn có chi phí O(số store); phần băm phụ thuộc số khoá/URL phân biệt.
  Chưa có rate limit app. DevOps cần đặt nginx `limit_req` và `client_max_body_size 1m`; thay đổi hạ tầng ngoài PR này.
- Mỗi môi trường dùng push key riêng. Sau reverse proxy tin cậy, bật `proxy_mode` và cấu hình URL public đúng.
  Đây là hướng dẫn triển khai, PR không tự thay cấu hình môi trường. Cấu hình mẫu và checklist: [DEPLOY_WEBHOOK_OPS.md](DEPLOY_WEBHOOK_OPS.md) (#27).
- F3 đã được xử lý trong issue #26 như mô tả trên; payload UTF-8 hợp lệ giữ nguyên chữ ký cũ.

## Đã bỏ qua, chưa kiểm tra, rủi ro còn lại

Không thêm rate limit, chống replay hoặc thay đổi cấu hình nghiệp vụ.
Issue #26 chỉ đổi dữ liệu truyền vào hook chữ ký của core từ text sang raw bytes.
Chưa đo tải thực tế, chênh lệch thời gian qua mạng hoặc gọi Shopee thật.
Không tuyên bố chống dò bằng thời gian tuyệt đối; route app có chi phí theo tổng số store.
Nhánh #13 được phép push vào PR #24 sau kiểm thử; không merge/deploy. Cần QA/SA xác nhận phần bổ sung trước phát hành.

# Vận hành webhook Shopee: reverse proxy, proxy_mode, push key (issue #27)

Hướng dẫn này chuẩn bị sẵn phần hạ tầng cho các rủi ro đã chấp nhận ở
[B6 / #13](WEBHOOK_REVIEW_B6.md). Repo không tự đổi cấu hình môi trường:
mỗi môi trường (staging, prod) phải làm và kiểm theo checklist dưới đây
thì #27 mới đóng được.

Cấu hình mẫu: [`deploy/nginx-omni-shopee.conf`](deploy/nginx-omni-shopee.conf).

## 1. Nginx: rate limit và giới hạn body

- `limit_req_zone ... zone=omni_shopee_webhook rate=10r/s` (khối `http`) và
  `limit_req zone=omni_shopee_webhook burst=50 nodelay` chỉ trên hai route
  `/omni/shopee/webhook` và `/omni/shopee/webhook/<store_id>`. Vượt ngưỡng trả `429`
  tại nginx, không vào Odoo, nên không tốn chi phí O(số store) của route app.
- `client_max_body_size 1m` trên hai route này, khớp `max_content_length` 1 MiB
  của Odoo. Body lớn hơn bị nginx trả `413` trước khi tới Odoo.
- Mức `10r/s`, `burst=50` là mặc định thận trọng. Shopee gửi push từ một nhóm IP
  chung cho mọi shop, nên khoá theo IP có thể chặn cả push thật khi có đợt cao điểm.
  Sau 1–2 tuần chạy staging/prod, xem log `429` (`grep ' 429 ' access.log | grep omni/shopee`)
  và nâng `rate`/`burst` nếu có push hợp lệ bị chặn. Shopee gửi lại push khi nhận mã khác 2xx,
  và cron nhập đơn định kỳ vẫn bù đơn bị lỡ.

Kiểm tra sau khi áp dụng:

```bash
nginx -t && systemctl reload nginx
# 413 tại nginx (body 1 MiB + 1 byte)
head -c 1048577 /dev/zero | curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST --data-binary @- https://<host>/omni/shopee/webhook          # mong đợi 413
# 401 đồng nhất khi thiếu chữ ký
curl -s -X POST -d '{}' https://<host>/omni/shopee/webhook             # {"error": "Unauthorized"}
# 429 khi vượt ngưỡng (chạy từ máy test, không phải IP Shopee). Gửi song song:
# gửi tuần tự qua Internet thường chậm hơn 10 r/s nên không bao giờ chạm ngưỡng.
seq 1 120 | xargs -P 20 -I{} curl -s -o /dev/null -w '%{http_code}\n' -X POST -d '{}' \
  https://<host>/omni/shopee/webhook | sort | uniq -c                   # có dòng 429
```

## 2. Odoo: `proxy_mode` sau reverse proxy tin cậy

Trong `odoo.conf` của từng môi trường:

```ini
[options]
proxy_mode = True
http_interface = 127.0.0.1   ; hoặc IP mạng nội bộ; không mở 8069/8072 ra Internet
dbfilter = ^CHANGE_ME$       ; mỗi tên miền đúng một database (xem README)
```

- Chỉ bật `proxy_mode` khi Odoo **chỉ** nhận kết nối từ nginx (bind localhost hoặc
  firewall chặn 8069/8072 từ ngoài). Nếu không, client có thể giả `X-Forwarded-*`.
- Nginx phải **đặt** `X-Forwarded-For $remote_addr` (không nối chuỗi) và
  `X-Forwarded-Host`, `X-Forwarded-Proto` như file mẫu.
- Đặt `web.base.url` = URL public `https://<host>` và bật `web.base.url.freeze`.
  HMAC của Shopee ký cả URL; Odoo thử URL request (đúng scheme/host nhờ `proxy_mode`)
  và URL ghép từ `web.base.url`. URL đăng ký Push trên Shopee Open Platform phải trùng
  một trong hai URL này, nếu không mọi push trả 401.

Kiểm tra: gửi push thử từ Shopee Open Platform (Push Mechanism → Test), log Odoo
không có 401 cho request đó; trên Odoo, store nhận được bản ghi dữ liệu thô.

## 3. Push key riêng cho từng môi trường

Push key (field `Shopee Push Partner Key` trên store Shopee, `shopee_push_partner_key`, chỉ Omnichannel Administrator thấy) dùng để
xác thực webhook. Nếu để trống, code dùng tạm Partner Key, nên phải đặt rõ.

Checklist cho mỗi môi trường:

- [ ] Staging dùng app Shopee **test/sandbox** riêng; prod dùng app **live** riêng.
      Không dùng chung partner key hoặc push key giữa staging và prod.
- [ ] Mỗi store Shopee trên mỗi môi trường có `Shopee Push Partner Key` được nhập rõ,
      không để trống dựa vào Partner Key.
- [ ] Push URL đăng ký trên Shopee của mỗi app trỏ đúng tên miền môi trường đó.
- [ ] Khoá lưu trong trình quản lý secret của đội (không trong repo, ticket, chat);
      ghi người giữ và ngày xoay khoá gần nhất.
- [ ] Khi khôi phục DB prod sang staging: xoá/thay toàn bộ partner key, push key,
      access/refresh token trên staging ngay sau restore, trước khi bật cron.
- [ ] Khi nghi lộ khoá: tạo push key mới trên Shopee, cập nhật Odoo, thử push,
      rồi thu hồi khoá cũ.

## 4. Tiêu chí đóng #27 trên từng môi trường

| Hạng mục | Staging | Prod |
|---|---|---|
| `limit_req` trên `/omni/shopee/webhook*`, thử ra `429` | ☐ | ☐ |
| `client_max_body_size 1m`, thử ra `413` tại nginx | ☐ | ☐ |
| `proxy_mode = True`, Odoo không mở cổng ra ngoài, `web.base.url` đúng | ☐ | ☐ |
| Push thử từ Shopee qua proxy được chấp nhận (2xx) | ☐ | ☐ |
| Push key riêng cho môi trường, đã nhập trên mọi store | ☐ | ☐ |

## Giới hạn tần suất trong Odoo (#66)

Route `/omni/shopee/webhook` dùng hai tham số hệ thống (`ir.config_parameter`).
Cả hai nhận số nguyên dương và dùng 60 khi giá trị thiếu hoặc không hợp lệ.

| Tham số | Hạn mức trong mỗi cửa sổ 60 giây |
|---|---|
| `omni_shopee.webhook_app_rate_limit_per_minute` | Tổng request được chuyển tới bước xác thực |
| `omni_shopee.webhook_app_rate_limit_per_ip_per_minute` | Request được chuyển tới bước xác thực từ một IP |

Mỗi database có bộ đếm riêng trong từng worker Odoo. Các worker và máy chủ
đếm độc lập. Worker đọc lại tham số ở request đầu tiên của cửa sổ tiếp theo.
Hai mặc định bằng nhau để webhook Shopee qua cùng một dải IP có thể dùng đủ
hạn mức tổng. Đặt ngưỡng IP thấp hơn ngưỡng tổng để một IP hết quota trước
khi dùng hết quota tổng.

Odoo kiểm tra hạn mức trước khi tìm store hoặc tính HMAC. Request được nhận
vào bước xác thực tiêu tốn cả hai hạn mức, kể cả khi thiếu hoặc sai chữ ký.
Vượt một trong hai ngưỡng thì trả cùng response 401 `{"error": "Unauthorized"}`.
Giới hạn body 1 MiB áp dụng cho cả hai route. Route theo store tiếp tục dùng
một push key mỗi request.

## Đã bỏ qua, chưa kiểm tra, rủi ro

- Chưa chạy trên server staging/prod thật (chưa có server). Các ngưỡng `limit_req`
  là mặc định, chưa đo theo lưu lượng Shopee thật.
- Mỗi request app được Odoo chuyển vào bước xác thực vẫn có chi phí O(số store).
- Nếu có CDN/load balancer đứng trước nginx, `$remote_addr` là IP của lớp đó: cần
  `real_ip_header`/`set_real_ip_from` cho đúng dải IP, nếu không rate limit gộp mọi client.

## Connector signature contract

`_verify_channel_signature(store, raw_body: bytes, signature)` must sign raw bytes,
never decode the body or format its Python representation. For `url|body` HMACs,
use core's `_omni_signing_message(url, raw_body)`; URLs containing `|` are rejected.
Core checks the bytes contract before calling the hook and validates strict UTF-8
only after authentication succeeds. Contract violations fail authentication without
logging body data; controllers return the same generic 401 response.

## Inbox webhook Shopee (#142)

`omni_shopee.inbox_enabled` mặc định tắt. Sau khi nâng module, hai route tiếp tục
tạo job qua dispatcher trực tiếp cho tới khi bật cờ. Khi bật, push hợp lệ được ghi
vào inbox trước khi ACK 200. Hai route dùng chung unique key theo store và event.
Push trùng đã nhận vẫn được ACK khi đầy backlog. Push mới trả 503 và `Retry-After`
khi số bản pending nhìn thấy trong giao dịch đạt trần mềm `pending_hard_limit`. Các request đồng thời
có thể cùng thấy số lượng dưới trần và làm hàng chờ vượt ngưỡng trong thời gian ngắn.
Kiểm tra và giới hạn tần suất ở biên vẫn chạy trước khi ghi inbox.

Code 3 dùng mã đơn, trạng thái, mốc cập nhật và `completed_scenario` nếu có. Code 4
dùng mã đơn, mã gói, mã vận đơn và mốc cập nhật nếu có. Code 29 dùng SHA-256 của
`data` canonical với tiền tố `v1h`, vì log o20 lưu `return_sn` đã được trích cho
job và chưa xác nhận schema gốc. Cách này dedupe khi các giá trị retry giống nhau,
kể cả khi thứ tự key object hoặc metadata ở envelope thay đổi. Thay đổi nội dung
hoặc thứ tự phần tử mảng trong `data` có thể sinh khóa khác.

| Tham số `omni_shopee.inbox_*` | Mặc định |
|---|---:|
| `enabled` | Tắt |
| `batch_size` | 50, trần 50 |
| `retry_base_seconds`, `retry_max_seconds` | 30, 900 |
| `max_attempts` | 5 |
| `pending_warn_age_seconds`, `pending_critical_age_seconds` | 300, 900 |
| `pending_warn_count`, `pending_hard_limit` | 5.000, 50.000 |
| `backpressure_retry_seconds` | 300 |
| `failed_alert_age_seconds` | 86.400 |
| `retention_days` | 7 kể từ `done_at` |
| `cleanup_batch_size` | 1.000 |

Cron inbox hoạt động độc lập với cờ nhận mới. Khi backlog tăng, đường tiếp nhận
đánh thức lại cron sau mỗi nhóm tối đa 25 record đang chờ để xử lý trường hợp
request đến đúng lúc cron kết thúc lô trước. Mỗi event dùng một savepoint và
commit chung job đã tạo với trạng thái done. `TO_RETURN` chuyển cả xử lý trạng
thái và đối soát sang dispatcher worker. Chỉ nhóm hệ thống được đọc inbox. Sau
dispatch thành công, xóa payload, giữ khóa trong thời gian retention. Bản pending
và failed giữ payload để vận hành xử lý. Không ghi body, chữ ký hay khóa HMAC
vào log. Theo dõi lỗi job OCA riêng với lỗi chuyển event từ inbox sang queue.

### Bật inbox và rollback

1. Nâng module để ORM tạo schema. Xác nhận cờ tắt và dùng DB test riêng để kiểm tra
   HMAC, push trùng, 503 và retry. Không seed từ job cũ.
2. Trong cửa sổ ít tải, chờ job webhook của dispatcher cũ drain rồi bật cờ. Xác nhận
   push được ACK, inbox chuyển done, job thuộc đúng store/công ty và backlog giảm.
   Các retry tối đa ba giờ của job hoàn tất trước cutover có thể lại được tiếp nhận.
   Handler phải hội tụ khi chạy lại. DB mới không có các job cũ này.
3. Muốn rollback, tắt cờ để đẩy request mới về luồng cũ. Giữ cron inbox và worker
   queue chạy tới khi pending về 0. Xử lý hoặc bàn giao có biên nhận các event failed
   và kiểm job đã sinh trước khi dừng cron inbox. Giữ bảng, payload chưa xử lý và
   khóa chưa hết hạn. Không downgrade schema hoặc đổi callback trong bước này.

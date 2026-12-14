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

## Giới hạn tần suất trong Odoo (#66, #142)

Bốn tham số hệ thống (`ir.config_parameter`) áp dụng trên cả hai route. Các giá trị
là số nguyên dương. Nếu thiếu hoặc không hợp lệ, Odoo dùng mặc định.

| Tham số | Mặc định mỗi 60 giây | Phạm vi |
|---|---:|---|
| `omni_shopee.webhook_app_rate_limit_per_minute` | 3.000 | Mọi request được nhận vào bước xác thực của một DB |
| `omni_shopee.webhook_app_rate_limit_per_ip_per_minute` | 1.200 | Request từ một IP trước xác thực |
| `omni_shopee.webhook_shop_rate_limit_per_minute` | 600 | Request đã xác thực cho một shop, gộp cả hai route |
| `omni_shopee.webhook_failed_auth_threshold_per_ip_per_minute` | 40 | Ngưỡng ghi một cảnh báo xác thực thất bại cho một IP |

- Trước HMAC, giới hạn chống flood dựa vào IP nguồn và tổng DB. Mọi request được
  nhận vào bước xác thực đều tiêu tốn quota này. Khi vượt ngưỡng, Odoo chưa đọc body
  hay tra store.
- Sau HMAC, đối chiếu shop trong payload với store đã xác thực rồi mới trừ quota
  theo shop của store. Verify không có shop dùng giới hạn IP và DB.
- Throttling trả `429` với `Retry-After` là số giây còn lại của cửa sổ, làm tròn lên.
  Dữ liệu `shop_id` do client khai và việc chữ ký đúng hay sai không phải là điều kiện
  throttle: bước sau xác thực dùng định danh từ bản ghi store đã ràng buộc. Mọi lỗi
  xác thực vẫn trả `401 {"error": "Unauthorized"}`. Bộ đếm lỗi chỉ phát cảnh báo
  khi chạm ngưỡng, không hạn chế push hợp lệ từ cùng IP.
- Cửa sổ và bộ đếm nằm trong bộ nhớ riêng của từng worker và DB. Mỗi máy chủ có
  bộ đếm riêng. Tham số được đọc khi bắt đầu cửa sổ mới. Giới hạn body 1 MiB
  vẫn áp dụng độc lập cho cả hai route.
- Khi deploy, kiểm tra giá trị đã đặt trên DB. Các override cũ được giữ và có
  thể vẫn đặt ngưỡng 60. Đối chiếu `429` ở nginx và Odoo riêng, vì nginx vẫn áp
  dụng cấu hình `rate`/`burst` của nó và có thể chặn một đợt dồn trước Odoo.

## Connector signature contract

`_verify_channel_signature(store, raw_body: bytes, signature)` must sign raw bytes,
never decode the body or format its Python representation. For `url|body` HMACs,
use core's `_omni_signing_message(url, raw_body)`; URLs containing `|` are rejected.
Core checks the bytes contract before calling the hook and validates strict UTF-8
only after authentication succeeds. Contract violations fail authentication without
logging body data; controllers return the same generic 401 response.

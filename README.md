# odoo-omnichannel

Core tích hợp sàn thương mại điện tử dành cho Odoo 20 Enterprise, phục vụ các doanh nghiệp Việt Nam với Shopee là sàn đầu tiên. Hệ thống tách biệt hoàn toàn khỏi framework của bên thứ ba, giữ vững logic nghiệp vụ chuẩn, bảo đảm dữ liệu và bộ kiểm thử toàn diện.

## Danh sách module

- `omni_core`: Phần khung dùng chung (cửa hàng, xác thực OAuth/webhook, lưu trữ dữ liệu thô, dựng đơn, ánh xạ, khách hàng, xử lý theo trạng thái, job qua OCA `queue_job`). *(Hiện có)*
- `omni_shopee`: Kết nối, nhập đơn, giao vận, tồn kho, sản phẩm Shopee. *(Lát 1)*
- `omni_shopee_return`: Đơn hoàn và hoàn tiền Shopee. *(Lát 2)*
- `omni_shopee_payment`: Đối soát escrow, credit note Shopee. *(Lát 2)*
- `omni_shopee_wallet`: Đối soát ví Shopee. *(Lát 3)*
- `omni_shopee_invoice`: Tất toán hoá đơn phí dịch vụ hàng tháng. *(Lát 3)*

## Môi trường & Lệnh test

Stack dev Docker Compose đặt tại `~/Workspaces/odoo/20.0`:

```bash
docker compose up -d
```

Lệnh chạy kiểm thử chuẩn trên database mới:

```bash
docker compose exec -T db dropdb -U odoo --if-exists --force omni_test
docker compose exec -T odoo odoo -c /etc/odoo/odoo.conf -d omni_test -i web_enterprise,omni_core \
  --test-enable --test-tags /omni_core --without-demo=all --stop-after-init \
  --workers=0 --http-port=8079
```

*Lưu ý:* Trong Odoo 20 (`odoo/tests/suite.py`), bộ thống kê test theo module (`odoo.tests.stats`) tính cả entry `setUpClass` và `tearDownClass` của mỗi test class. Do đó, một test class gồm 2 test method sẽ ghi nhận 4 tests trong thống kê.

## Yêu cầu triển khai Webhook

Webhook chạy với `auth="public"`, không có tham số database trong đường dẫn. Do đó khi triển khai, mỗi database phải có tên miền riêng hoặc cấu hình `dbfilter` chọn đúng một database cho mỗi tên miền tiếp nhận webhook.

## Cảnh báo đồng bộ

Cài chung với `sale_shopee` không gây lỗi model/field vì các trường mở rộng của core đều dùng tiền tố `omni_`. Tuy nhiên, **tuyệt đối không cho `sale_shopee` và `omni_shopee` cùng đồng bộ một shop** để tránh xung đột dữ liệu và nhân đôi đơn hàng.

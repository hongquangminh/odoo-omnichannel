# odoo-omnichannel

Module Odoo 19 (Enterprise/Community) tái sử dụng cho nhiều khách hàng, kết nối kênh bán ngoài vào Odoo.
Odoo là nguồn dữ liệu duy nhất cho sản phẩm, giá, tồn kho và đơn hàng; Website, POS, Loyalty dùng tính năng chuẩn.

| Module | Vai trò |
|---|---|
| `omni_channel_base` | Model `omni.channel` (1 bản ghi = 1 shop), mapping sản phẩm `omni.product.binding`, đơn bán gắn kênh, cron 15 phút import đơn + đẩy tồn |
| `omni_shopee` | Connector Shopee Open Platform v2: ủy quyền shop, đồng bộ sản phẩm theo SKU, import đơn, đẩy tồn |

## Cài đặt

1. Thêm thư mục repo vào `addons_path`, cập nhật danh sách app, cài `omni_shopee`.
2. **Sales > Configuration > Omnichannel**: tạo kênh loại Shopee, chọn kho, Sales Team, khách hàng mặc định.
3. Nhập Partner ID / Partner Key (từ Shopee Open Platform), bấm **Authorize on Shopee**.
   Redirect URL đăng ký trên Shopee phải trùng `web.base.url` của Odoo.
4. Bấm **Sync Products**: sản phẩm Shopee được map theo `SKU` = `Internal Reference` (`default_code`). Dòng đỏ là chưa map, map tay.
5. Cron *Omnichannel: import orders and push stock* chạy mỗi 15 phút.

## Quy tắc đơn Shopee

- `UNPAID`: bỏ qua đến khi thanh toán. Đã thanh toán (`READY_TO_SHIP` trở đi): tạo và xác nhận đơn bán.
- `CANCELLED` / `IN_CANCEL`: hủy đơn bán tương ứng.
- Giá dòng lấy `model_discounted_price` của Shopee. Thuế nên cấu hình **đã gồm thuế** (price included) cho sản phẩm bán trên sàn.
- Đơn lỗi (thường do SKU chưa map) được ghi log và thử lại ở lần chạy sau.

## Chạy test

```
odoo-bin -d test_db --addons-path=<odoo>/addons,<repo> -i omni_shopee --test-tags /omni_shopee --stop-after-init
```

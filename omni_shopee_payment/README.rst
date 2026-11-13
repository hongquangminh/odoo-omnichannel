Shopee Escrow & Credit Notes — Odoo 20
======================================

Đối soát tiền Shopee đã release với hoá đơn gốc, credit note và phí;
mỗi đơn có một ``omni.shopee.escrow``. Phụ thuộc ``omni_shopee_return`` và
``account``. Không gọi API thật khi chạy test.

Checklist triển khai bắt buộc
-----------------------------

.. note::
   Các bước 1–3 port có điều chỉnh từ
   ``integration_shopee_payment/README.rst`` (P/), phần
   **Operator Deployment & Setup Checklist** tại commit ``7c945c2`` của XEDAP.
   Không port bước Legacy Orders Review vì lát 2 không migration/backfill.
   Các bước 4–6 là hướng dẫn mới cho quyền cron và triển khai lát 2.

1. Tạo journal ngân hàng **Ví Shopee**. Mọi phương thức thanh toán vào/ra
   phải có ``payment_account_id`` (outstanding). Cấu hình đối tác nhà cung cấp
   Shopee, tài khoản **Phải trả Shopee tạm tính** loại ``liability_payable``
   có đối trừ, và tài khoản chi phí điều chỉnh. Có thể cấu hình riêng TK phí
   cố định, dịch vụ, thanh toán, AMS, vận chuyển, ship hoàn và phí khác;
   thiếu TK phí riêng thì dùng TK phải trả tạm tính. Không ghi cứng mã TK.

2. Trong trạng thái đơn của cửa hàng, bật ``create_invoice`` /
   ``validate_invoice`` phù hợp tại ``SHIPPED`` (hoặc ``TO_CONFIRM_RECEIVE``),
   cấu hình journal hoá đơn. **Không thêm cờ ghi payment vào trạng thái đơn.**
   Lát 2 không chuyển ràng buộc ``register_payment`` / ``apply_advance_payment``
   của XEDAP vì không có các cờ đó; payment tự động chỉ tạo qua escrow.

3. Trong cửa hàng → Shopee → **Shopee Payment Settings**, chọn journal,
   đối tác, TK phí/tạm tính, TK điều chỉnh và ``shopee_escrow_start_date``.
   ``shop_tz`` phải đúng: mốc bắt đầu là 00:00 ngày shop, ngày payment và
   credit note cũng tính theo múi giờ shop, không theo user cron.
   Kiểm ngưỡng lệch ``shopee_payment_tolerance`` (mặc định 1.0), thời gian
   chờ ``shopee_escrow_wait_days`` (7 ngày) và ``shopee_auto_credit_note``.
   Hai TK doanh thu tuỳ chọn cho khách giữ hàng
   (``shopee_return_allowance_account_id``) và hàng thực nhập trả
   (``shopee_return_goods_account_id``) phải khác nhau, cùng công ty;
   để trống thì giữ TK doanh thu sản phẩm. Sau đó bật
   ``shopee_escrow_sync_enabled``.

4. **Trước go-live, tạo user cron chuyên dụng khác OdooBot / uid=1.**
   Gán đủ ba nhóm ``omni_core.group_omni_user``,
   ``sales_team.group_sale_salesman``, ``account.group_account_user``.
   Allowed companies phải chứa mọi công ty có cửa hàng cần xử lý.
   Rule sở hữu/đội bán hàng phải cho phép user đọc và xử lý toàn bộ đơn gốc
   và đơn hoàn liên quan, không chỉ đơn của chính mình.
   Trong Scheduled Actions, gán ``user_id`` của
   ``omni_shopee_payment.ir_cron_shopee_escrow`` cho user này.
   Gán các cron đồng bộ đơn hoàn cho tài khoản vận hành phù hợp nếu chúng
   cũng kích hoạt job kế toán. Không có user hay quyền nào được tự tạo bởi XML.
   Cron uid=1 ghi WARNING mỗi lượt nhưng vẫn chạy; ``sudo(False)`` không thể
   tắt quyền superuser của uid=1. Cảnh báo không thay thế bước cấu hình này.

5. **Trước nâng cấp từ bản trước ``5d08e37``**, dừng cron/worker liên quan,
   kiểm tra các ``queue.job`` escrow đã enqueue trước commit đó, đặc biệt
   job ``_shopee_sync_escrow`` / identity ``shopee_escrow:<store>:<order_sn>``.
   Job cũ có thể lưu ``su=True``; đổi user cron không sửa quyền đã lưu trong job.
   Lưu bằng chứng, huỷ/dọn job cũ còn chờ theo quy trình vận hành, rồi xếp
   lại bằng user thường đủ quyền; không phát lại trực tiếp job mang ``su=True``.
   Chỉ bật lại xử lý khi đã kiểm user, công ty và quyền job mới.

6. Cấu hình queue và đủ worker trong ``odoo.conf``::

      [queue_job]
      channels = root:4,root.shopee:2

   Cron escrow chạy mỗi giờ: A khám phá release; B thử lại escrow ``ready``;
   C bù credit note; D kiểm hoàn sau đối soát. Stage C chỉ quét đơn hoàn có
   ``create_date`` trong **90 ngày gần nhất**; quá hạn cần tạo credit note tay.
   Stage C cũng là đường bù khi user kho hoàn tất nhận hàng mà không có nhóm
   Invoicing, hoặc trigger gặp khoá bận.

Khám phá release dùng cửa sổ tối đa 14 ngày, chồng 24 giờ với lần trước.
Nếu vượt 10.000 đơn/giờ và không thể chia nhỏ thêm thì phát sinh
``EscrowListingIncomplete``; mốc không tiến qua lát quét thiếu.
Các lát hoàn chỉnh trước đó vẫn được giữ. Theo dõi cảnh báo, xử lý phạm vi
bị nghẽn trước khi tiếp tục; không tự đẩy con trỏ qua khoảng chưa quét đủ.

Trạng thái và xử lý tay
-----------------------

.. note::
   Port rút gọn từ P/README.rst, phần **Escrow Lifecycle & States** và
   **Manual Actions & Safety Guards** tại ``7c945c2``; đổi tên model sang ``omni.*``.

* ``pending``: chưa có release; ``ready``: đã release, chờ chứng từ/bằng chứng
  hoàn tiền. Hết số ngày chờ hoặc lệch ngoài ngưỡng thì ``to_review``.
* ``posted``: đã tạo payment kèm phí hoặc chỉ đối trừ khi tổng bằng 0.
  Số liệu và lịch sử chốt được đóng băng; evidence hoàn tiền cập nhật riêng,
  không sửa bút toán cũ. Dòng phí gắn ``move_line_id`` cho lát 3.
* ``skipped``: thiếu đơn gốc hoặc đã xử lý tay. **Thử lại** đưa ``to_review``
  về luồng tự động; **Đánh dấu đã xử lý tay** cần lý do.
* Chỉ quản lý kế toán được **Huỷ đối soát** hoặc **Mở lại**. Huỷ chỉ gỡ các
  đối trừ thuộc lần chốt; từ chối nếu payment đã đối trừ với chứng từ khác
  hoặc đối trừ gốc bị gỡ tay. Luôn ghi lý do và lịch sử.
* Cờ **Hoàn sau đối soát** theo credit note muộn còn mở; đóng credit note
  thì cờ/activity đóng, gỡ đối trừ thì cờ có thể bật lại. Nhiều khoản thu lại
  sau release cần kế toán đối chiếu cùng luồng ví ở lát 3.

Quyền và khác biệt so với XEDAP
-------------------------------

Menu **Omnichannel → Operations → Shopee Escrow** và
**Kế toán → Shopee Escrow → Đối soát escrow** dành cho kế toán.
Kế toán không cần quyền Omnichannel để xử lý escrow; helper nội bộ chỉ đọc
cấu hình kế toán sau khi kiểm công ty, không cấp quyền đọc cửa hàng/bí mật.
Nút **Lấy escrow** trên đơn bán yêu cầu đồng thời Omnichannel và Accounting,
cùng quyền đọc cửa hàng (thay đổi hành vi đã duyệt). Salesman đọc escrow
theo công ty nhưng không đọc được ``raw_data`` qua ORM; trên form số liệu thô
chỉ hiện cho quản lý kế toán. Đơn liên kết escrow bắt buộc cùng công ty.

Phạm vi và nguồn
----------------

OPL-1; tác giả module Odoo 20: Minh Hong. Nội dung mới: user cron, dọn job cũ,
giới hạn discovery, quyền và đổi đường dẫn menu. Không port hướng dẫn cấp
Integration Manager cho kế toán của nguồn. Đối soát ví, hoá đơn phí tháng,
migration/backfill và wizard hoàn tay ngoài Shopee không thuộc lát 2.

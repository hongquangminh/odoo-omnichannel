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
   để trống thì giữ TK doanh thu sản phẩm. Chưa bật
   ``shopee_escrow_sync_enabled`` cho đến khi hoàn thành các bước dưới.

4. **Trước khi bật đồng bộ escrow hoặc returns, gán user cron chuyên dụng
   khác OdooBot / uid=1.** Gán đủ ba nhóm ``omni_core.group_omni_user``,
   ``sales_team.group_sale_salesman``, ``account.group_account_user``.
   Allowed companies phải chứa mọi công ty có cửa hàng cần xử lý.
   Rule sở hữu/đội bán hàng phải cho phép user đọc và xử lý toàn bộ đơn gốc
   và đơn hoàn liên quan, không chỉ đơn của chính mình.
   Trong Scheduled Actions, gán ``user_id`` của cả ba tác vụ cho user này:

   * ``omni_shopee_payment.ir_cron_shopee_escrow`` — mỗi giờ.
   * ``omni_shopee_return.ir_cron_shopee_sync_returns`` — mỗi giờ, quét 3 giờ.
   * ``omni_shopee_return.ir_cron_shopee_sync_returns_daily`` — mỗi ngày, quét 7 ngày.

   Hai entrypoint cron dừng ngay và ghi đúng một ERROR mỗi lượt nếu
   ``env.su=True``, bao gồm uid=1 và user thường đang được nâng quyền;
   không tìm cửa hàng, gọi API, ghi dữ liệu hoặc enqueue job. Hạ
   ``sudo(False)`` không tắt được quyền superuser của uid=1.
   XML ``noupdate="1"`` không tự sửa ``user_id`` khi nâng cấp; phải kiểm và
   gán lại trên database thực tế. Không có user hay quyền nào được tự tạo bởi XML.

5. **Trước nâng cấp**, dừng cron/worker liên quan và rà mọi ``queue.job``
   Shopee cũ còn chờ có recordset lưu ``su=True``, tối thiểu các method
   ``_shopee_sync_escrow``, ``_shopee_post_from_backlog``,
   ``_shopee_credit_note_safely``, ``_shopee_process_return`` và mọi job
   phát sinh từ chúng. Không giới hạn theo commit hoặc chỉ lọc identity
   ``shopee_escrow:*`` vì sẽ bỏ sót các luồng backlog, credit note và returns.
   Đổi ``ir.cron.user_id`` không sửa quyền đã lưu trong job.
   Lưu bằng chứng, huỷ/dọn các job này theo quy trình vận hành; cho user
   thường đủ quyền xếp lại hoặc đối soát tay. Không phát lại trực tiếp job
   mang ``su=True``. Sau khi kiểm user, công ty, quyền job mới và cấu hình
   queue ở bước 6, mới bật ``shopee_escrow_sync_enabled`` và đồng bộ returns.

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

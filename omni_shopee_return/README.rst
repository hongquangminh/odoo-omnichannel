Shopee Returns & Refunds — Odoo 20
==================================

Đơn hoàn là ``sale.order`` có ``omni_is_return=True``, số lượng âm,
liên kết đơn và dòng gốc. Module phụ thuộc ``omni_shopee`` và ``sale_stock``;
phần nền đơn hoàn được viết mới, không phụ thuộc ``a1_sale_return``.

Cấu hình
--------

.. note::
   Mục này port từ ``integration_shopee_return/README.rst`` (R/), phần
   **Configuration** tại commit ``7c945c2`` của XEDAP; đổi tên trường,
   màn hình và đường dẫn webhook sang lát 2 Odoo 20.

1. **Trước khi bật đồng bộ returns**, tạo user cron thường khác OdooBot /
   uid=1, đủ ba nhóm ``omni_core.group_omni_user``,
   ``sales_team.group_sale_salesman``, ``account.group_account_user``.
   Allowed companies phải chứa các công ty có cửa hàng, rule sở hữu/đội bán
   hàng phải cho phép xử lý toàn bộ đơn gốc và đơn hoàn liên quan.
   Gán ``user_id`` trong Scheduled Actions:

   * ``omni_shopee_return.ir_cron_shopee_sync_returns`` — mỗi giờ, quét 3 giờ.
   * ``omni_shopee_return.ir_cron_shopee_sync_returns_daily`` — mỗi ngày, quét 7 ngày.
   * ``omni_shopee_payment.ir_cron_shopee_escrow`` — mỗi giờ, nếu cài payment.

   Hai entrypoint cron dừng ngay, ghi một ERROR mỗi lượt khi ``env.su=True``
   (uid=1 hoặc user thường được nâng quyền), trước khi tìm cửa hàng, gọi API,
   ghi dữ liệu hay enqueue job. XML ``noupdate="1"`` không tự sửa ``user_id``
   khi nâng cấp; phải kiểm và gán user trên database thực tế.
   Trước khi bật lại worker/đồng bộ, hoàn thành bước 5 checklist nâng cấp
   trong `README payment <../omni_shopee_payment/README.rst>`_: rà mọi
   ``queue.job`` Shopee cũ còn chờ có recordset lưu ``su=True``, gồm returns
   và job phát sinh; không chỉ lọc identity ``shopee_escrow:*``. Đổi
   ``ir.cron.user_id`` không sửa job đã lưu; lưu bằng chứng, huỷ/dọn theo
   quy trình rồi cho user thường đủ quyền xếp lại hoặc đối soát tay.
   Khi có payment, hoàn thành thêm cấu hình queue trong checklist đó.

2. Trong cửa hàng Shopee tại Omnichannel, cấu hình:

   * ``shopee_auto_confirm_returns``: tự xác nhận đơn hoàn hợp lệ.
   * ``shopee_return_dest_location_id``: vị trí nhận hàng hoàn nội bộ,
     thuộc công ty cửa hàng và cây vị trí của kho giao một bước.
     Kho nhiều bước dùng tuyến nhập chuẩn.
   * ``shopee_webhook_return``: bật nhận cập nhật yêu cầu hoàn.
   * ``shop_tz``: múi giờ thực tế của shop, ví dụ ``Asia/Ho_Chi_Minh``.

3. Bật Push Code 29 trên Shopee Open Platform, trỏ về một trong hai URL:

   * ``https://<domain>/omni/shopee/webhook``
   * ``https://<domain>/omni/shopee/webhook/<store_id>``

   Mỗi tên miền phải chọn đúng một database bằng ``dbfilter``.
   Chữ ký và bí mật Push phải khớp cấu hình cửa hàng.

Vận hành
--------

.. note::
   Port có điều chỉnh từ R/README.rst, phần **Operational Guidelines**
   tại ``7c945c2``: queue, yêu cầu hoàn chờ đơn gốc và việc cần xem xét.

Các job chạy trên ``root.shopee``. Cấu hình ``odoo.conf``::

   [queue_job]
   channels = root:4,root.shopee:2

Cron mỗi giờ quét 3 giờ; cron hằng ngày quét lại 7 ngày. Trạng thái đơn
``TO_RETURN`` kích hoạt đối chiếu 2 giờ. Yêu cầu chưa có đơn gốc được nhớ ở
``omni.shopee.order.skipped.return`` và phát lại khi đơn gốc đến, kể cả ngoài
cửa sổ 7 ngày; theo dõi kết quả ``pending`` / ``done`` / ``closed``.

Khi có việc cần xem xét, kiểm sản phẩm, số lượng đã giao và số lượng đã trả
trước khi xác nhận tay. Đơn ``REFUND_ONLY`` và yêu cầu đã ở trạng thái cuối
khi nhập lần đầu giữ ở nháp để tránh sinh tồn kho ảo. ``CLOSED`` không tự
chứng minh đã hoàn tiền; cờ ``omni_shopee_refund_paid`` chỉ bật khi đã thấy
``REFUND_PAID`` và không tự tắt. Huỷ yêu cầu sau khi nhập trả đã hoàn thành
không huỷ hàng đã nhận, mà tạo cảnh báo cho người xử lý.

Khi cài ``omni_shopee_payment``, user kho không có quyền Invoicing chỉ hoàn
tất nhập kho; cron Stage C tạo credit note sau, không tạo activity lỗi quyền.
Stage C chỉ quét đơn hoàn được tạo trong 90 ngày gần nhất; đơn quá hạn
cần kế toán tạo credit note tay. Trước go-live, hoàn thành checklist user cron,
công ty và queue.job cũ trong ``omni_shopee_payment/README.rst``.

Khác biệt đã duyệt so với XEDAP
-------------------------------

Không chuyển ràng buộc cờ ghi payment theo trạng thái: lát 2 không có các cờ
đó; payment tự động đi qua escrow. Nút **Lấy escrow** yêu cầu đồng thời
Omnichannel và Accounting, cùng quyền đọc cửa hàng. Kế toán dùng menu
**Kế toán → Shopee Escrow** mà không cần được cấp quyền Omnichannel.

Giấy phép và phạm vi
--------------------

OPL-1; tác giả module Odoo 20: Minh Hong. Nội dung port nêu nguồn tại từng mục;
không port phần Dependencies/Authors/Changelog của nguồn. Không có migration,
backfill, wizard tạo hoàn tay cho đơn ngoài Shopee, đối soát ví hoặc hoá đơn
phí tháng trong module này.

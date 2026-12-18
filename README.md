# odoo-omnichannel

Core tích hợp sàn thương mại điện tử dành cho Odoo 20 (nền Community, chạy được cả trên Enterprise), phục vụ các doanh nghiệp Việt Nam với Shopee là sàn đầu tiên. Code được viết lại, không phụ thuộc và không chép code của module `integration` (VentorTech); hạ tầng job nền chỉ dùng OCA `queue_job`. Mỗi bảo đảm nghiệp vụ đều gắn với test chứng minh (xem [`docs/GUARANTEES.md`](docs/GUARANTEES.md)).

## Phiên bản & nền tảng

- **Phiên bản đích: chỉ Odoo 20.** Module không cài được lên Odoo 19 (khác `ir.access`, `escape_like_value`, `get_str`/`set_str`, `mail_tracking`...). Không có nhánh 19.0.
- **Nền Community, Enterprise tuỳ chọn.** `depends` chỉ gồm module Community và OCA `queue_job`; CI chạy image Community. Trên Enterprise, module chạy như nhau, không cần module EE nào.
- **Connector chuẩn Enterprise** (`sale_shopee`, `sale_tiktok`, `sale_lazada`): Shopee dùng `omni_*` cho mọi lát, vì bản chuẩn không có hoàn hàng, đối soát escrow, credit note, ví, hoá đơn phí, tồn kho theo vị trí hay webhook (#5). Với TikTok/Lazada, chạy thử connector chuẩn trên staging trước khi quyết định viết `omni_tiktok`/`omni_lazada`.

## Danh sách module

- `omni_core`: Phần khung dùng chung (cửa hàng, khung webhook, lưu trữ dữ liệu thô, dựng đơn, ánh xạ, khách hàng, xử lý theo trạng thái, job qua OCA `queue_job`). *(Lát 0–1, đã có)*
- `omni_shopee`: Kết nối, nhập đơn, giao vận, tồn kho, sản phẩm Shopee. *(Lát 1, đã có)*
- `omni_shopee_return`: Đơn hoàn và hoàn tiền Shopee. *(Lát 2)*
- `omni_shopee_payment`: Đối soát escrow, credit note Shopee. *(Lát 2)*
- `omni_mrp`: Combo dạng kit (BoM `phantom`), đưa kit vào đẩy tồn, chụp công thức kit trên dòng bán. *(Lát MRP)*
- `omni_shopee_return_mrp`: Cầu nối `auto_install`: trả combo đúng thành phần đã giao, chặn credit note khi nhận thiếu. *(Lát MRP)*
- `omni_shopee_wallet`: Đồng bộ và đối soát ví Shopee. *(Lát 3B)*
- `omni_shopee_invoice`: Tất toán hoá đơn phí dịch vụ hàng tháng. *(Lát 3)*
- `omni_shopee_report`: Báo cáo lãi lỗ Shopee theo cửa hàng. *(FIN-01)*

## Môi trường & Lệnh test

Stack dev Docker Compose đặt tại `~/Workspaces/odoo/20.0`:

```bash
docker compose up -d
```

Lệnh chạy kiểm thử 9 module trên database mới (CI cài cùng 9 module, có thêm job cài riêng `omni_core`; `queue_job` lấy từ OCA/queue, xem `.github/workflows/ci.yml`):

```bash
docker compose exec -T db dropdb -U odoo --if-exists --force omni_test
docker compose exec -T odoo odoo -c /etc/odoo/odoo.conf -d omni_test \
  -i omni_core,omni_shopee,omni_shopee_payment,omni_shopee_return,omni_mrp,omni_shopee_return_mrp,omni_shopee_invoice,omni_shopee_wallet,omni_shopee_report \
  --test-enable --test-tags /omni_core,/omni_shopee,/omni_shopee_payment,/omni_shopee_return,/omni_mrp,/omni_shopee_return_mrp,/omni_shopee_invoice,/omni_shopee_wallet,/omni_shopee_report \
  --without-demo=True --stop-after-init \
  --workers=0 --http-port=8079
```

Chỉ cần thử `omni_core`: dùng `-i omni_core --test-tags /omni_core` để kiểm cả dependency của core khi không cài các connector. `--without-demo=all` là cú pháp cũ; từ Odoo 19 giá trị phải là boolean.

*Lưu ý:* Trong Odoo 20 (`odoo/tests/suite.py`), bộ thống kê test theo module (`odoo.tests.stats`) tính cả entry `setUpClass` và `tearDownClass` của mỗi test class. Do đó, một test class gồm 2 test method sẽ ghi nhận 4 tests trong thống kê.

## Yêu cầu triển khai Webhook

Webhook chạy với `auth="public"`, không có tham số database trong đường dẫn. Do đó khi triển khai, mỗi database phải có tên miền riêng hoặc cấu hình `dbfilter` chọn đúng một database cho mỗi tên miền tiếp nhận webhook.

Hai đường dẫn Shopee (cấp store và cấp app) giới hạn body 1 MiB, vượt giới hạn trả `413` trước khi tính HMAC. Với body trong giới hạn, cả hai trả cùng `401` với body `{"error": "Unauthorized"}` cho store/shop lạ, thiếu/sai Authorization, sai HMAC hoặc shop không khớp. Chỉ phân tích JSON sau HMAC hợp lệ và chỉ trả 2xx khi chữ ký thuộc đúng store có `shop_id` khớp. Đường dẫn cấp app phải kiểm mọi store Shopee trước khi đọc shop từ JSON, dùng lại HMAC cho các store chung khoá/URL, nên vẫn có chi phí tăng theo số store; chi tiết và giới hạn giảm chênh lệch thời gian: [B6 / issue #13](docs/WEBHOOK_REVIEW_B6.md).

Reverse proxy (nginx `limit_req`, `client_max_body_size 1m`), `proxy_mode` và push key riêng cho từng môi trường: [hướng dẫn vận hành webhook / issue #27](docs/DEPLOY_WEBHOOK_OPS.md).

Giới hạn tần suất hiện hành và cách cấu hình cho cả hai route Shopee được nêu trong [hướng dẫn triển khai webhook](docs/DEPLOY_WEBHOOK_OPS.md#giới-hạn-tần-suất-trong-odoo-66-142).

## Đối soát ví Shopee (lát 3B)

Module `omni_shopee_wallet` đồng bộ ví Shopee của từng cửa hàng, giữ sổ giao dịch ví liền mạch và ghi sổ từng giao dịch vào chứng từ của lát 2 (thanh toán escrow, credit note, bút toán ví, rút tiền), giao dịch không khớp thì chuyển xem xét hoặc ghi vào TK chờ xử lý. Hướng dẫn cấu hình, cron, queue, ngưỡng tự tắt cron của Odoo 20 và cách xử lý đứt chuỗi: [`omni_shopee_wallet/README.rst`](omni_shopee_wallet/README.rst); các bảo đảm và test chứng minh: [`docs/GUARANTEES.md`](docs/GUARANTEES.md).

- **Phân quyền:** kế toán **không cần** quyền Omnichannel. Cài đặt ví nằm ở mục *Shopee Wallet Settings* của cửa hàng (nhóm `omni_core.group_omni_manager`); kế toán chỉ làm việc trên giao dịch ví, kiểm tra số dư và trạng thái đồng bộ, hiển thị theo `store_name`, không đọc bản ghi cửa hàng.
- **Menu:** hai mục **Wallet Transactions**, **Wallet Balance Checks** nằm ở **Omnichannel → Finance**, còn **Wallet Sync** ở **Omnichannel → Technical** (quản trị viên, chế độ debug), dành cho `account.group_account_user` và `account.group_account_manager` (trong Odoo 20 quản lý kế toán chỉ kéo theo `group_account_invoice`, nên cả hai nhóm được ghi trên từng menu và trên menu cha). Chỉ **quản lý kế toán** được: đóng credit note có chênh lệch, huỷ ghi sổ, mở lại, chấp nhận đứt chuỗi, đặt lại số dư đầu kỳ; kế toán được thử lại, ghi vào TK chờ và đánh dấu đã xử lý thủ công.
- **Cảnh báo ghi trên bản ghi kế toán đọc được:** hoạt động cảnh báo (đứt chuỗi từ lần thứ ba, đồng bộ dừng, trang sai định dạng, rút tiền trễ) nằm trên giao dịch ví hoặc trạng thái đồng bộ, không bao giờ trên `omni.store`, nên người nhận mở được liên kết mà không cần đọc cửa hàng.
- **Cron:** đặt `user_id` của `omni_shopee_wallet.ir_cron_shopee_wallet` cho cùng user thường đã dùng cho cron escrow và đơn hoàn; `uid=1` làm cron dừng trước mọi việc. Cần `max_cron_threads` tối thiểu 2.

## Phân quyền

Hệ thống phân tách quyền hạn giữa hai nhóm người dùng:

- **`Omnichannel / User`** (`omni_core.group_omni_user`): Xem thông tin cửa hàng và bấm kích hoạt các tác vụ nhập đơn. Khi người dùng bấm nút ("Nhập đơn ngay", nhập lại đơn bỏ qua, thử lại đơn lỗi), job nền được xếp hàng và thực thi dưới quyền của chính người dùng đó. Do đó, để nhập đơn từ nút bấm, người dùng cần được cấp thêm quyền Bán hàng (`sales_team.group_sale_salesman`), quyền tạo Liên hệ (`base.group_partner_manager`), cùng quyền Kho và Kế toán (Invoicing) phù hợp với các bước xử lý trạng thái đơn hàng (được kiểm chứng qua bài test `test_omni_user_import_end_to_end`).
- **Tiến trình nhập đơn định kỳ**: Chạy tự động dưới quyền user của cron.
- **Dữ liệu nhập và cấu hình trạng thái**: User chỉ đọc `omni.order.state`; chỉ Administrator được tạo/sửa/xoá quy trình. User giữ quyền tạo/đọc/sửa `omni.input.record` và `omni.external.mapping` để job dưới quyền người bấm lưu dữ liệu thô, trạng thái xử lý và ánh xạ; không được xoá hai loại bản ghi này. Administrator giữ đủ quyền tạo/đọc/sửa/xoá.
- **Cron escrow và returns (bắt buộc trước khi bật đồng bộ)**: Tạo user riêng khác OdooBot/uid=1, có đủ `omni_core.group_omni_user`, `sales_team.group_sale_salesman_all_leads` (bao gồm `sales_team.group_sale_salesman`, tránh lỗi `AccessError` do rule *Personal Order Lines* khi đơn gốc thuộc salesman khác), `account.group_account_user`; allowed companies chứa mọi công ty có store, quyền sở hữu/đội bán hàng cho phép xử lý tất cả đơn liên quan. Gán `user_id` của cả `omni_shopee_payment.ir_cron_shopee_escrow`, `omni_shopee_return.ir_cron_shopee_sync_returns` và `omni_shopee_return.ir_cron_shopee_sync_returns_daily` cho user này. Hai entrypoint dừng trước mọi xử lý/enqueue và ghi một ERROR mỗi lượt nếu `env.su=True` (gồm uid=1 và user thường được nâng quyền). XML `noupdate="1"` không tự sửa `user_id` khi nâng cấp. Không tự tạo user/cấp quyền bằng XML.
- **Kế toán escrow**: Có menu riêng dưới Kế toán, không cần quyền Omnichannel. Nút **Lấy escrow** trên đơn bán cần cả Omnichannel và Accounting, cùng quyền đọc cửa hàng. Salesman không đọc được `raw_data`; escrow chỉ liên kết đơn cùng công ty. Trạng thái đơn chỉ tạo/post hoá đơn, không có cờ ghi payment; payment tự động đi qua escrow.
- **Kế toán hoá đơn phí**: Bốn mục menu (danh sách và nhập) dưới Omnichannel và dưới Kế toán, dành cho nhóm kế toán; kế toán không cần quyền Omnichannel để nhập hoá đơn phí hay tất toán. Cửa hàng được chọn qua helper hẹp (chỉ đọc `omni.store` của công ty được phép, trả về id và tên) nên kế toán không đọc được bản ghi cửa hàng; list, lọc, nhóm và tìm kiếm theo `store_name`.
- **`Omnichannel / Administrator`** (`omni_core.group_omni_manager`): Dành cho quản trị viên cấu hình cửa hàng và quản lý danh mục/kho: kết nối Shopee OAuth, nhập sản phẩm Shopee, xuất tồn kho và quản lý/đồng bộ vị trí kho (`omni.store.location`).

## Cảnh báo đồng bộ

Cài chung với `sale_shopee` không gây lỗi model/field vì các trường mở rộng của core đều dùng tiền tố `omni_`. Tuy nhiên, **tuyệt đối không cho `sale_shopee` và `omni_shopee` cùng đồng bộ một shop** để tránh xung đột dữ liệu và nhân đôi đơn hàng.

`omni_shopee` chặn kích hoạt cửa hàng nếu model tuỳ chọn `shopee.shop` có bản ghi cùng `shop_identifier` với `active=True`, không giới hạn công ty hay trạng thái Shopee (`status`). Cần lưu trữ shop ở `sale_shopee` trước khi kích hoạt `omni_shopee`. Chốt chặn cũng áp dụng khi tạo cửa hàng đang hoạt động, ghi trực tiếp trạng thái, đổi mã shop hoặc chuyển kênh của cửa hàng đang hoạt động; không thêm phụ thuộc `sale_shopee`.

**Giới hạn:** Chốt chặn chỉ kiểm tra khi cấu hình phía `omni_shopee` thay đổi. Bật lại/tạo shop từ phía `sale_shopee` sau đó, cấu hình xung đột đã tồn tại trước khi nâng cấp, hoặc hai giao dịch kích hoạt đồng thời ở hai connector chưa được ngăn chặn. Kế thừa model chuẩn để chặn chiều ngược lại bằng cơ chế Odoo cần module cầu nối phụ thuộc cả hai connector; không dùng vá động registry trong module này. Quản trị viên phải giữ một connector duy nhất hoạt động cho mỗi shop, kể cả khi có nhiều database Odoo.

## Nâng cấp marker cảnh báo (#28)

Khi nâng `omni_shopee`, `omni_shopee_return` và `omni_shopee_payment` lên
`20.0.1.0.1`, cập nhật cả ba module trước khi chạy lại worker/cron. Script nâng cấp
chuyển activity To-Do cũ sang loại riêng cho import giữ mốc, import cần kỹ thuật và
lỗi hạch toán escrow. Cảnh báo lệch tiền hoàn giữ nguyên loại thông điệp cũ, được gắn
`mail.message.omni_shopee_refund_key` theo ID tiền tệ và số tiền; nội dung dịch chỉ
để hiển thị. Các marker này không phụ thuộc ngôn ngữ đang bật hoặc bản dịch hiện tại.

Script nhận diện tiêu đề tiếng Anh/Việt đã phát hành, kể cả khi `vi_VN` đã tắt;
không sửa người nhận, nội dung hoặc xoá cảnh báo trùng đã có. Với chatter, chỉ gắn
marker cho notification trên đơn thuộc store Shopee (đơn hoàn tính theo store của đơn gốc) có tiêu đề và số tiền/tiền tệ
cũ nhận diện được. Cảnh báo đã sửa tay, bản dịch tuỳ chỉnh trước nâng cấp hoặc đơn
đã đổi tiền tệ cần rà soát riêng. Đây là bước chuyển dữ liệu một lần; lúc chạy
không còn so tiêu đề hay nội dung thông điệp để quyết định tạo cảnh báo mới.

## Đẩy tồn theo biến động và combo (lát MRP)

Chi tiết kỹ thuật: [`omni_core`](omni_core/README.rst), [`omni_mrp`](omni_mrp/README.rst), [`omni_shopee_return_mrp`](omni_shopee_return_mrp/README.rst). Tóm tắt vận hành:

- **Khai combo:** sản phẩm hàng hoá, **bắt buộc bật `is_storable`** (không bật thì bán và trả combo đều không có giá vốn), BoM loại Kit (`phantom`), thành phần cũng `is_storable`; ánh xạ combo với SKU Shopee; không nhập tồn cho chính combo; hạn chế sửa BoM combo đang bán (đơn trả của đơn bán trước khi sửa bị giữ ở nháp).
- **Một đường gửi duy nhất:** cron toàn cục `ir_cron_omni_inventory_dispatch` chạy mỗi phút. Cron hằng giờ của từng shop, nút **Export Inventory** và việc bật lại đẩy tồn **chỉ xếp việc** (ghi yêu cầu đồng bộ toàn bộ), không tự gửi; shop lớn có thể cần nhiều lượt chạy.
- **Mốc 5 phút:** thay đổi tồn phải lên Shopee trong 5 phút, hoặc người nhận cảnh báo của shop có một activity "đẩy tồn trễ" (`omni_inventory_late:<store>`). Activity này **không tự hoàn tất**: người nhận đọc rồi đánh dấu xong. `max_cron_threads` phải **ít nhất 2**, vì mốc 5 phút cần một luồng cron rảnh.
- **Ngoại lệ của mốc 5 phút:** tồn dự báo (`virtual_available`), hạn dùng (`product_expiry`), listing bị Shopee từ chối (một activity `omni_inventory_refused:<store>`, không thử lại), lỗi ghi sổ thay đổi (chỉ cron hằng giờ bù), và tổng "có thể bán" có thể vượt hàng thật khi các combo dùng chung thành phần.
- **Ngoại lệ superuser:** cron đẩy tồn chạy bằng `base.user_root` có chủ đích (anh chốt, spec 6.3). Khác với cron escrow và hoàn hàng của lát 2 ở mục Phân quyền (hai cron đó dừng khi `env.su=True`): bộ đẩy chỉ đọc sổ, hàng chờ, ánh xạ, tồn; gọi API; ghi hàng chờ và activity cảnh báo; không ghi đơn hay chứng từ kế toán.
- **Trả combo:** đơn trả Shopee có dòng kit bị giữ ở nháp (activity `omni_kit_hold:<đơn trả>`) trước khi tạo phiếu nhập nếu thiếu công thức đã lưu, công thức lẫn, BoM hiện tại khác công thức đã bán, hoặc đã có phiếu trả ngoài luồng. Credit note bị chặn (cả tự động lẫn bấm tay, cả hai chính sách lập hoá đơn) cho tới khi nhận đủ từng thành phần của dòng trả; trong lúc thiếu có activity `omni_kit_missing:<đơn trả>` liệt kê phần thiếu, tự hoàn tất khi nhận đủ.

## Bảo đảm nghiệp vụ & Kỹ thuật

Danh sách bảo đảm nghiệp vụ (Spec 5.3) và test chứng minh từng bảo đảm nằm ở [`docs/GUARANTEES.md`](docs/GUARANTEES.md).

## Đối soát Shopee (lát 2)

Escrow nằm tại **Omnichannel → Finance → Settle Escrow** và lối tắt **Kế toán → Shopee Marketplace**. Cả hai menu dành cho nhóm kế toán; yêu cầu hoàn chờ đơn gốc nằm ở **Omnichannel → Exceptions**. Kế toán không cần quyền Omnichannel để thử lại escrow hoặc đánh dấu đã xử lý tay; chỉ quản lý kế toán được huỷ đối soát và mở lại bản ghi đã xử lý tay.

Nút **Lấy escrow** trên đơn bán yêu cầu đồng thời quyền Omnichannel, quyền kế toán và quyền đọc cửa hàng. Nút chỉ làm mới số liệu, không cấp mốc release cho escrow chưa được phát hành. Cấu hình trạng thái đơn chỉ tạo/post hoá đơn; không thêm cờ ghi payment khi dùng `omni_shopee_payment`. Payment tự động chỉ được tạo qua luồng đối soát escrow.

Trước nâng cấp, dừng cron/worker liên quan và rà mọi `queue.job` Shopee cũ còn chờ có recordset lưu `su=True`, tối thiểu `_shopee_sync_escrow`, `_shopee_post_from_backlog`, `_shopee_credit_note_safely`, `_shopee_process_return` và mọi job phát sinh từ chúng. Không giới hạn theo commit hoặc chỉ lọc identity `shopee_escrow:*`. Lưu bằng chứng, huỷ/dọn theo quy trình rồi cho user thường đủ quyền xếp lại hoặc đối soát tay; không phát lại trực tiếp job `su=True`. Đổi `ir.cron.user_id` không sửa quyền đã lưu trong job. Xem bước 5 checklist nâng cấp trong [README payment](omni_shopee_payment/README.rst). `shop_tz` phải đúng. Stage C chỉ bù đơn hoàn tạo trong 90 ngày gần nhất; quá hạn kế toán tạo credit note tay. User kho không có Invoicing nhận hàng bình thường, Stage C xử lý kế toán sau. Discovery quá 10.000 đơn/giờ có thể gặp `EscrowListingIncomplete`; mốc chỉ tiến qua lát đã quét đủ.

Cấu hình queue:

```ini
[queue_job]
channels = root:4,root.shopee:2
```

Checklist chi tiết và ghi chú phần port từ XEDAP `7c945c2`: [đơn hoàn](omni_shopee_return/README.rst), [escrow và credit note](omni_shopee_payment/README.rst). Nội dung lát 2 trong mục Phân quyền/Đối soát trên đây là hướng dẫn mới theo spec và quyết định triển khai; nội dung port README được chỉ rõ tại từng mục trong hai README module.

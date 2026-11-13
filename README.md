# odoo-omnichannel

Core tích hợp sàn thương mại điện tử dành cho Odoo 20 Enterprise, phục vụ các doanh nghiệp Việt Nam với Shopee là sàn đầu tiên. Code được viết lại, không phụ thuộc và không chép code của module `integration` (VentorTech); hạ tầng job nền chỉ dùng OCA `queue_job`. Mỗi bảo đảm nghiệp vụ đều gắn với test chứng minh (xem cuối tài liệu).

## Danh sách module

- `omni_core`: Phần khung dùng chung (cửa hàng, khung webhook, lưu trữ dữ liệu thô, dựng đơn, ánh xạ, khách hàng, xử lý theo trạng thái, job qua OCA `queue_job`). *(Lát 0–1, đã có)*
- `omni_shopee`: Kết nối, nhập đơn, giao vận, tồn kho, sản phẩm Shopee. *(Lát 1, đã có)*
- `omni_shopee_return`: Đơn hoàn và hoàn tiền Shopee. *(Lát 2)*
- `omni_shopee_payment`: Đối soát escrow, credit note Shopee. *(Lát 2)*
- `omni_shopee_wallet`: Đối soát ví Shopee. *(Lát 3)*
- `omni_shopee_invoice`: Tất toán hoá đơn phí dịch vụ hàng tháng. *(Lát 3)*

## Môi trường & Lệnh test

Stack dev Docker Compose đặt tại `~/Workspaces/odoo/20.0`:

```bash
docker compose up -d
```

Lệnh chạy kiểm thử chuẩn trên database mới (CI chạy cùng dạng lệnh này với `-i omni_core,omni_shopee`; `queue_job` lấy từ OCA/queue, xem `.github/workflows/ci.yml`):

```bash
docker compose exec -T db dropdb -U odoo --if-exists --force omni_test
docker compose exec -T odoo odoo -c /etc/odoo/odoo.conf -d omni_test \
  -i web_enterprise,omni_core,omni_shopee \
  --test-enable --test-tags /omni_core,/omni_shopee --without-demo=True --stop-after-init \
  --workers=0 --http-port=8079
```

Chỉ cần thử `omni_core`: bỏ `omni_shopee` khỏi `-i` và `/omni_shopee` khỏi `--test-tags`. `--without-demo=all` là cú pháp cũ; từ Odoo 19 giá trị phải là boolean.

*Lưu ý:* Trong Odoo 20 (`odoo/tests/suite.py`), bộ thống kê test theo module (`odoo.tests.stats`) tính cả entry `setUpClass` và `tearDownClass` của mỗi test class. Do đó, một test class gồm 2 test method sẽ ghi nhận 4 tests trong thống kê.

## Yêu cầu triển khai Webhook

Webhook chạy với `auth="public"`, không có tham số database trong đường dẫn. Do đó khi triển khai, mỗi database phải có tên miền riêng hoặc cấu hình `dbfilter` chọn đúng một database cho mỗi tên miền tiếp nhận webhook.

## Phân quyền

Hệ thống phân tách quyền hạn giữa hai nhóm người dùng:

- **`Omnichannel / User`** (`omni_core.group_omni_user`): Xem thông tin cửa hàng và bấm kích hoạt các tác vụ nhập đơn. Khi người dùng bấm nút ("Nhập đơn ngay", nhập lại đơn bỏ qua, thử lại đơn lỗi), job nền được xếp hàng và thực thi dưới quyền của chính người dùng đó. Do đó, để nhập đơn từ nút bấm, người dùng cần được cấp thêm quyền Bán hàng (`sales_team.group_sale_salesman`), quyền tạo Liên hệ (`base.group_partner_manager`), cùng quyền Kho và Kế toán (Invoicing) phù hợp với các bước xử lý trạng thái đơn hàng (được kiểm chứng qua bài test `test_omni_user_import_end_to_end`).
- **Tiến trình nhập đơn định kỳ**: Chạy tự động dưới quyền user của cron.
- **Cron escrow và returns (bắt buộc trước khi bật đồng bộ)**: Tạo user riêng khác OdooBot/uid=1, có đủ `omni_core.group_omni_user`, `sales_team.group_sale_salesman`, `account.group_account_user`; allowed companies chứa mọi công ty có store, quyền sở hữu/đội bán hàng cho phép xử lý tất cả đơn liên quan. Gán `user_id` của cả `omni_shopee_payment.ir_cron_shopee_escrow`, `omni_shopee_return.ir_cron_shopee_sync_returns` và `omni_shopee_return.ir_cron_shopee_sync_returns_daily` cho user này. Hai entrypoint dừng trước mọi xử lý/enqueue và ghi một ERROR mỗi lượt nếu `env.su=True` (gồm uid=1 và user thường được nâng quyền). XML `noupdate="1"` không tự sửa `user_id` khi nâng cấp. Không tự tạo user/cấp quyền bằng XML.
- **Kế toán escrow**: Có menu riêng dưới Kế toán, không cần quyền Omnichannel. Nút **Lấy escrow** trên đơn bán cần cả Omnichannel và Accounting, cùng quyền đọc cửa hàng. Salesman không đọc được `raw_data`; escrow chỉ liên kết đơn cùng công ty. Trạng thái đơn chỉ tạo/post hoá đơn, không có cờ ghi payment; payment tự động đi qua escrow.
- **`Omnichannel / Administrator`** (`omni_core.group_omni_manager`): Dành cho quản trị viên cấu hình cửa hàng và quản lý danh mục/kho: kết nối Shopee OAuth, nhập sản phẩm Shopee, xuất tồn kho và quản lý/đồng bộ vị trí kho (`omni.store.location`).

## Cảnh báo đồng bộ

Cài chung với `sale_shopee` không gây lỗi model/field vì các trường mở rộng của core đều dùng tiền tố `omni_`. Tuy nhiên, **tuyệt đối không cho `sale_shopee` và `omni_shopee` cùng đồng bộ một shop** để tránh xung đột dữ liệu và nhân đôi đơn hàng.

## Bảo đảm nghiệp vụ & Kỹ thuật (Spec 5.3)

Mỗi bảo đảm trong thiết kế hệ thống được kiểm chứng qua các bài kiểm thử tự động của Lát 1 (hoặc được đánh dấu Lát 2 / chưa có test):

- **Quét đơn theo cửa sổ thời gian (9.5b):** Quét theo cửa sổ thời gian (tối đa 15 ngày, chia đôi khi quá 100 đơn, chồng 1 giây ở biên), không dựa vào cursor; mỗi lượt quét mang `run_id`, job cũ bị từ chối trước khi gọi Shopee: `omni_shopee/tests/test_order_sweep.py::TestOrderSweep::test_windows_cover_every_second_under_every_bound_reading`, `omni_shopee/tests/test_import_run_guard.py::TestImportRunGuard::test_stale_page_of_an_older_run_is_refused`, `omni_shopee/tests/test_import_sweep.py::TestImportSweep::test_350_orders_no_cursor`.
- **Cửa sổ dày & Tự đối chiếu (9.5c):** Tách theo trạng thái khi cửa sổ dày, vẫn dày thì giữ mốc (`hold`), tự bắt đầu đối chiếu một lần, mở khoá chỉ khi quét trọn chứng minh đủ đơn; quản lý `shopee_orders_since` và `shopee_order_history_floor`: `omni_shopee/tests/test_import_dense.py::TestImportDense::test_dense_second_split_by_status_imports_everything`, `omni_shopee/tests/test_import_dense.py::TestImportDense::test_dense_status_in_the_middle_holds_the_resume_date`, `omni_shopee/tests/test_import_auto_recovery.py::TestImportAutoRecovery::test_marking_the_same_hold_twice_starts_one_chain`, `omni_shopee/tests/test_import_auto_recovery.py::TestImportAutoRecovery::test_recovery_started_by_the_hold_releases_the_resume_date`, `omni_shopee/tests/test_import_auto_recovery.py::TestImportAutoRecovery::test_unprovable_scope_stays_held_with_a_technical_todo`, `omni_shopee/tests/test_import_recovery.py::TestImportRecovery::test_history_scan_finds_what_the_cursor_missed`, `omni_shopee/tests/test_import_recovery.py::TestImportRecovery::test_release_keeps_the_run_end_margin_for_an_older_dense_window`.
- **Lượt nhập không chồng nhau:** Lượt cron mới không chạy khi lượt trước còn job trang đang chờ hoặc chạy (bỏ qua job treo quá 30 phút); job trang mang `identity_key` riêng (`<key>-page-<n>`); mốc nhập không được đẩy khi còn đơn bị giữ (`run_is_held`); ghi mốc đồng bộ của cửa hàng sau khi gọi HTTP xong, không giữ khoá dòng cửa hàng trong lúc chờ Shopee: `omni_core/tests/test_receive_orders.py::TestReceiveOrdersRunOverlap::test_scheduled_run_skipped_while_a_page_runs`, `omni_core/tests/test_receive_orders.py::TestReceiveOrdersRunOverlap::test_scheduled_run_skipped_while_the_next_page_waits`, `omni_core/tests/test_receive_orders.py::TestReceiveOrdersRunOverlap::test_next_page_is_not_merged_into_a_waiting_scheduled_run`, `omni_core/tests/test_receive_orders.py::TestReceiveOrdersRunOverlap::test_job_started_long_ago_does_not_block`, `omni_core/tests/test_receive_orders.py::TestReceiveOrdersPagination::test_terminal_held_run_does_not_advance_checkpoint`, `omni_core/tests/test_receive_orders.py::TestReceiveOrdersRunOverlap::test_sync_date_written_after_the_store_answered`.
- **Lùi mốc an toàn:** Mốc nhập đơn lùi 300 giây sau lần chạy; lần chạy rỗng vẫn đẩy mốc (!210); mốc cũ hơn 15 ngày không bị kẹp (!199): `omni_shopee/tests/test_import_sweep.py::TestImportSweep::test_resume_moves_to_the_run_end_minus_the_margin`, `omni_shopee/tests/test_import_sweep.py::TestImportSweep::test_an_empty_run_resumes_at_the_same_contract`, `omni_shopee/tests/test_import_sweep.py::TestImportSweep::test_forty_day_backlog_is_swept_without_cut`.
- **Tổng đơn khớp escrow:** Voucher Shopee, xu, khuyến mãi thanh toán, voucher bên thứ ba, ShopeeVIP, bảo hiểm, bundle deal, đơn hoàn trước lần nhập đầu (Phase 7, !159 đến !163): `omni_shopee/tests/test_shopee_order_parser.py::TestShopeeOrderParser::test_amount_total_with_every_adjustment_matches_lines`, `omni_shopee/tests/test_shopee_order_parser.py::TestShopeeOrderParser::test_amount_total_adds_back_external_party_voucher`, `omni_shopee/tests/test_shopee_order_parser.py::TestShopeeOrderParser::test_amount_total_takes_off_product_insurance`, `omni_shopee/tests/test_shopee_order_parser.py::TestShopeeOrderParser::test_returned_order_reads_amounts_from_buyer_payment_info`, `omni_shopee/tests/test_shopee_order_parser.py::TestShopeeOrderParser::test_bundle_deal_item_takes_its_price_from_the_escrow` (đối soát hạch toán escrow / thanh toán chi tiết ở lát 2).
- **Thử lại lỗi tạm thời và tranh chấp đồng thời:** Thử lại khi tạo khách hàng, ánh xạ ngoài, sản phẩm song song; thử lại lỗi tạm thời của Shopee ("Timestamp is expired", mã lỗi có namespace, phân loại an toàn mã lỗi số là non-transient và `error_busy` là transient): `omni_shopee/tests/test_shopee_hardening.py::TestShopeeOrderPartnerRace::test_duplicate_partner_external_is_retried`, `omni_core/tests/test_mapping.py::TestOmniMapping::test_07_concurrent_mapping_race_converts_to_retryable_job_error`, `omni_shopee/tests/test_shopee_product_create.py::TestShopeeProductCreateConcurrency::test_duplicate_external_code_is_retried_in_job`, `omni_shopee/tests/test_shopee_hardening.py::TestShopeeErrorClassification::test_is_transient_error_table`, `omni_shopee/tests/test_shopee_hardening.py::TestShopeeErrorClassification::test_a_numeric_error_code_is_classified_not_crashed_on`, `omni_shopee/tests/test_shopee_hardening.py::TestShopeeTransientRequestErrors::test_expired_timestamp_is_retried`, `omni_shopee/tests/test_shopee_hardening.py::TestShopeeHardening::test_escrow_namespaced_server_error_is_retried`.
- **Bảo mật token và làm mới tuần tự:** Tái sử dụng token đã làm mới ở tiến trình khác và phiên làm việc token trên cursor độc lập, làm mới tuần tự qua advisory lock khi tranh chấp đồng thời giữa các worker: `omni_shopee/tests/test_shopee_hardening.py::TestShopeeTokenSession::test_refresh_reuses_token_refreshed_elsewhere`, `omni_shopee/tests/test_shopee_store.py::TestShopeeStore::test_two_cursor_checkpoint_lock_does_not_block_token_session`, `omni_shopee/tests/test_shopee_hardening.py::TestShopeeTokenSession::test_concurrent_advisory_lock_contention_blocks_and_reuses_token`. URL và bí mật tuyệt đối không lọt vào exception/traceback, retryable job hay logs: `omni_shopee/tests/test_shopee_api_client.py::TestShopeeAPIClient::test_http_403_error_does_not_leak_access_token_in_traceback`, `omni_shopee/tests/test_shopee_api_client.py::TestShopeeAPIClient::test_transient_error_through_queued_path_does_not_leak_secret_in_retryable_job_error`, `omni_shopee/tests/test_shopee_api_client.py::TestShopeeAPIClient::test_stock_promotion_restricted_log_does_not_leak_secret_from_upstream_message`, `omni_shopee/tests/test_shopee_oauth_controller.py::TestShopeeOAuthController::test_token_exchange_error_does_not_leak_sensitive_url`.
- **Huỷ đơn an toàn:** Không huỷ khi phiếu xuất kho đã hoàn thành (`done`), ghi nhận cảnh báo thay vào đó: `omni_shopee/tests/test_shopee_hardening.py::TestShopeePollingStatusUpdate::test_cancel_after_done_delivery_is_blocked_and_polling_continues`.
- **Đơn hàng một kiện:** Một đơn chỉ gồm một kiện; đơn nhiều kiện báo lỗi `ValidationError`: `omni_shopee/tests/test_shopee_order_parser.py::TestShopeeOrderParser::test_parse_split_package_rejection`.
- **Thuế VAT 8% (9.5a):** VAT 8% đã gồm thuế trên dòng sản phẩm, giảm giá, voucher người bán, phí ship; tổng đơn không đổi: `omni_shopee/tests/test_shopee_sale_tax.py::TestShopeeSaleTaxOrderBuild::test_e2e_real_parser_seller_voucher_carries_tax`, `omni_shopee/tests/test_shopee_sale_tax.py::TestShopeeSaleTaxOrderBuild::test_discount_voucher_and_shipping_lines_carry_the_shop_tax`, `omni_shopee/tests/test_shopee_sale_tax.py::TestShopeeSaleTaxOrderBuild::test_product_line_carries_the_shop_tax`.
- **Đơn hoàn CLOSED (D8):** Đơn hoàn `CLOSED` không tự coi là đã hoàn tiền (lát 2: xử lý đơn hoàn và hoàn tiền tại module `omni_shopee_return` / `omni_shopee_payment`).

## Đối soát Shopee (lát 2)

Escrow nằm tại **Omnichannel → Operations → Shopee Escrow** và **Kế toán → Shopee Escrow → Đối soát escrow**. Cả hai menu dành cho nhóm kế toán; yêu cầu hoàn chờ đơn gốc có ở cả hai nhánh. Kế toán không cần quyền Omnichannel để thử lại escrow hoặc đánh dấu đã xử lý tay; chỉ quản lý kế toán được huỷ đối soát và mở lại bản ghi đã xử lý tay.

Nút **Lấy escrow** trên đơn bán yêu cầu đồng thời quyền Omnichannel, quyền kế toán và quyền đọc cửa hàng. Nút chỉ làm mới số liệu, không cấp mốc release cho escrow chưa được phát hành. Cấu hình trạng thái đơn chỉ tạo/post hoá đơn; không thêm cờ ghi payment khi dùng `omni_shopee_payment`. Payment tự động chỉ được tạo qua luồng đối soát escrow.

Trước nâng cấp, dừng cron/worker liên quan và rà mọi `queue.job` Shopee cũ còn chờ có recordset lưu `su=True`, tối thiểu `_shopee_sync_escrow`, `_shopee_post_from_backlog`, `_shopee_credit_note_safely`, `_shopee_process_return` và mọi job phát sinh từ chúng. Không giới hạn theo commit hoặc chỉ lọc identity `shopee_escrow:*`. Lưu bằng chứng, huỷ/dọn theo quy trình rồi cho user thường đủ quyền xếp lại hoặc đối soát tay; không phát lại trực tiếp job `su=True`. Đổi `ir.cron.user_id` không sửa quyền đã lưu trong job. Xem bước 5 checklist nâng cấp trong [README payment](omni_shopee_payment/README.rst). `shop_tz` phải đúng. Stage C chỉ bù đơn hoàn tạo trong 90 ngày gần nhất; quá hạn kế toán tạo credit note tay. User kho không có Invoicing nhận hàng bình thường, Stage C xử lý kế toán sau. Discovery quá 10.000 đơn/giờ có thể gặp `EscrowListingIncomplete`; mốc chỉ tiến qua lát đã quét đủ.

Cấu hình queue:

```ini
[queue_job]
channels = root:4,root.shopee:2
```

Checklist chi tiết và ghi chú phần port từ XEDAP `7c945c2`: [đơn hoàn](omni_shopee_return/README.rst), [escrow và credit note](omni_shopee_payment/README.rst). Nội dung lát 2 trong mục Phân quyền/Đối soát trên đây là hướng dẫn mới theo spec và quyết định triển khai; nội dung port README được chỉ rõ tại từng mục trong hai README module.

# Spec #104 (`UAT-20261207-05`): Công thức `ads_voucher_discount` trên đơn Shopee & Thuế cho dòng `OMNI-DIFF-POS`/`OMNI-DIFF-NEG`

- **Mã UAT:** `UAT-20261207-05` (Đợt 2, ưu tiên xử lý trước)
- **Issue:** `#104`
- **Module liên quan:** `omni_shopee` (`order_parser.py`, `models/omni_store_tax.py`), `omni_core` (`models/omni_store_order.py`)
- **Mức độ:** Major (hoặc Minor cho đơn hủy, nhưng ảnh hưởng cả đơn `COMPLETED` có hoàn tiền một phần)
- **Trạng thái:** **Đã duyệt — Minh Hong 07/12/2026**
  - **Phần A:** Chốt **A1** (đã tách PR `#113`).
  - **Phần B:** Chốt **B2 + B3** theo điều kiện chấp thuận của **LC** (để Omni-TC triển khai PR riêng).
- **Người lập:** Omni-FC (07/12/2026)

---

## 1. Bối cảnh & Bằng chứng UAT

### 1.1. Hiện tượng trên `omni_uat` (`db7be85`)
- Trên đơn `SO33` (`2612065H9K0VS5`, trạng thái `CANCELLED`), hệ thống sinh dòng `OMNI-DIFF-NEG` (`Price difference = -153.597đ`, `tax_ids = []`), trong khi toàn bộ dòng hàng/giảm giá/ship của đơn mang thuế `8% (Shopee Tax Included)`.
- Kiểm tra `raw_data` từ `get_escrow_detail_full` trên `omni_uat`:
  - `total_amount = 482.681`
  - `order_income.seller_return_refund = -812.420` (khác 0 → `is_returned()` trả `True`)
  - `order_income.voucher_from_shopee = 0`
  - `buyer_payment_info.shopee_voucher = -136.142`
  - `buyer_payment_info.ads_voucher_discount = -153.597`
  - Tổng voucher Shopee = `136.142 + 153.597 = 289.739đ` (khớp `discount_from_voucher_shopee`).

### 1.2. Nguyên nhân gốc trong code & đối chiếu 3.028 đơn thật trên `omni_uat`
Trong `omni_shopee/order_parser.py:55-65`:
```python
def order_total_adjustments(order_income, buyer_payment_info):
    if is_returned(order_income, buyer_payment_info):
        shopee = -_amount(buyer_payment_info, 'shopee_voucher') - _amount(buyer_payment_info, 'shopee_coins_redeemed')
        third_party = -_amount(buyer_payment_info, 'credit_card_promotion')
    else:
        shopee = _amount(order_income, 'voucher_from_shopee') + _amount(order_income, 'coins')
        promotion = max(_amount(order_income, 'payment_promotion'), _amount(order_income, 'credit_card_promotion'))
        third_party = promotion + _amount(order_income, 'voucher_from_external_party')
    charges = _amount(buyer_payment_info, 'shopeevip_subtotal') + _amount(buyer_payment_info, 'insurance_premium')
    return shopee, third_party, charges
```
Truy vấn chỉ đọc trên `omni_input_record` (`omni_uat`, 3.028 đơn) cho thấy **50 đơn** có `ads_voucher_discount != 0`:
- **29 đơn không hoàn (`seller_return_refund == 0`, nhánh `else`):**
  Shopee **đã gộp sẵn** `ads_voucher_discount` vào `order_income.voucher_from_shopee`. Ví dụ đơn `261127BYF4JE9T` (`COMPLETED`): `voucher_from_shopee = 147.172`, `buyer_payment_info.shopee_voucher = -69.478`, `buyer_payment_info.ads_voucher_discount = -77.694` (`69.478 + 77.694 = 147.172`). Nhánh `else` hiện tại **đã đúng**.
- **21 đơn có hoàn/hủy (`seller_return_refund != 0`, nhánh `if is_returned()`):**
  Gồm cả đơn `CANCELLED` (`2612065H9K0VS5`) lẫn đơn `COMPLETED` có hoàn một phần (`261129H0C6PUBK`, `261202SUYW5N3F`). Shopee đặt `order_income.voucher_from_shopee = 0` và tách voucher Shopee trên `buyer_payment_info` thành 2 trường âm: `shopee_voucher` và `ads_voucher_discount`. Nhánh `if is_returned()` bỏ sót `ads_voucher_discount` → `total_amount` thiếu đúng `abs(ads_voucher_discount)` → sinh `OMNI-DIFF-NEG` sai lệch!

Ngoài ra, trong `omni_core/models/omni_store_order.py:291`, `_omni_prepare_price_difference_vals()` luôn đặt `"tax_ids": [Command.clear()]` (không thuế) cho dòng `OMNI-DIFF-POS`/`OMNI-DIFF-NEG` (khi `|diff| > price_difference_tolerance` hoặc store không bật `shopee_multi_tax`).

---

## 2. Phân tích phương án

### Phần A — Công thức `order_total_adjustments()` cho `ads_voucher_discount`

| Phương án | Mô tả | Ưu điểm | Nhược điểm |
|---|---|---|---|
| **A1 (Đề xuất):** Chỉ cộng `-_amount(buyer_payment_info, 'ads_voucher_discount')` vào nhánh `is_returned()` | Giữ nguyên nhánh `else` (`voucher_from_shopee + coins`); nhánh `if is_returned()` thành `-shopee_voucher - shopee_coins_redeemed - ads_voucher_discount` (hoặc `+ abs(...)` để an toàn dấu nếu payload thay đổi, nhưng cần nhất quán với `_amount` âm của `buyer_payment_info`). | Khớp 100% dữ liệu thật Shopee trên cả 29 đơn thường và 21 đơn hủy/hoàn; không tính trùng voucher ở đơn thường; sửa gọn trong 1 hàm thuần, không đổi schema. | Phụ thuộc giả định Shopee luôn gộp `ads_voucher_discount` vào `voucher_from_shopee` khi `seller_return_refund == 0` (đã xác minh 100% trên 29/29 đơn thật). |
| **A2:** Dùng `buyer_payment_info` cho mọi đơn nếu có | Bỏ nhánh `order_income.voucher_from_shopee`, luôn tính từ `buyer_payment_info`. | Đồng nhất 1 nhánh công thức. | Rủi ro cao: `order_income` có các trường `payment_promotion` / `voucher_from_external_party` mà `buyer_payment_info` không luôn phản ánh đủ; phá vỡ logic ổn định của 2.978+ đơn thường đang chạy đúng. |

### Phần B — Chuẩn thuế cho dòng `OMNI-DIFF-POS` / `OMNI-DIFF-NEG` *(Đã duyệt theo điều kiện LC)*

> Lưu ý: Khi fix Phần A, đơn `2612065H9K0VS5` sẽ có `diff = 0` và **không sinh** dòng `OMNI-DIFF-NEG`. Phần B áp dụng cho các trường hợp vẫn phát sinh `OMNI-DIFF-POS`/`NEG` thật.

| Phương án | Mô tả | Ưu điểm | Nhược điểm / Rủi ro thuế |
|---|---|---|---|
| **B1:** Giữ nguyên `tax_ids = []` (không thuế) và gắn cờ `omni_tax_review_needed = True` | Khi `|diff| > tolerance`, tạo dòng chênh lệch không thuế và mở Activity yêu cầu kế toán kiểm tra trước khi xuất hóa đơn. | Không tự ý áp thuế suất cho khoản chênh lệch chưa rõ nguyên nhân (tránh kê khai sai thuế GTGT đầu ra nếu chênh lệch do phí/khoản không chịu thuế). | Nếu User/Cron tự động `action_post()` hóa đơn mà kế toán chưa kịp xử lý Activity, hóa đơn sẽ có dòng `tax_ids=[]` (không chịu thuế / KCT), có thể sai lệch tờ khai GTGT & HĐĐT nếu bản chất chênh lệch là doanh thu chịu thuế 8%/10%. |
| **B2 (Chốt có điều kiện LC):** Kế thừa thuế suất `price_include=True` cho đơn một thuế suất; đơn đa thuế suất không tự gán | Nếu toàn bộ dòng hàng trên đơn dùng **cùng 1 thuế suất** (`price_include=True`, ví dụ `8% Shopee Tax Included`), dòng `OMNI-DIFF` kế thừa thuế suất đó. Nếu đơn **đa thuế suất** (`8% + 10% + 0%`), **không tự gán thuế suất** (`tax_ids = []`). Dòng POS (`OMNI-DIFF-POS`) chỉ tự xử lý khi là làm tròn. | Tổng thanh toán (`amount_total`) không đổi vì là thuế `price_include=True`; doanh thu và VAT đầu ra được tách đúng tỷ lệ cho đơn một thuế suất; không đoán bừa thuế suất trên đơn đa thuế suất. | Cần chặn vào sổ & HĐĐT khi `|diff| > tolerance` (kết hợp B3) để kế toán kiểm tra trước khi phát hành. |
| **B3 (Chốt kết hợp B2):** Chặn mọi đơn có `|diff| > tolerance` — chặn cả vào sổ lẫn HĐĐT | Giữ hóa đơn ở trạng thái `draft`, gắn cờ `omni_tax_review_needed = True` cho **mọi đơn** có `|diff| > tolerance` (kể cả đơn 1 thuế suất lẫn đa thuế suất), chặn cả tự động/thủ công `action_post()` vào sổ lẫn phát hành HĐĐT cho đến khi kế toán duyệt. | An toàn tuyệt đối về tuân thủ thuế & HĐĐT (không bao giờ vào sổ hay phát hành hóa đơn sai thuế). | Làm chậm đối trừ Lát 2 Escrow cho các đơn ngoại lệ có `|diff| > tolerance` (tương tự luồng `to_review`). |

---

## 3. Quyết định chốt & Điều kiện LC (Đã duyệt — Minh Hong 07/12/2026)

1. **Phần A (Chốt):** Chọn **Phương án A1** — cộng `-_amount(buyer_payment_info, 'ads_voucher_discount')` vào nhánh `is_returned()` trong `omni_shopee/order_parser.py` (tách PR `#113`).
2. **Phần B (Chốt theo kết luận LC — B2 + B3 với 7 điều kiện bắt buộc):**
   - **Chặn mọi đơn có `|diff| > tolerance`:** Giữ hóa đơn ở `draft`, gắn `omni_tax_review_needed = True`, **chặn cả vào sổ (`action_post()`) lẫn phát hành HĐĐT** cho tới khi kế toán kiểm tra và duyệt.
   - **Đơn một thuế suất:** Dòng chênh lệch kế thừa thuế suất đó với `price_include=True`.
   - **Đơn đa thuế suất:** **Không tự gán thuế suất** (`tax_ids = []`), bắt buộc kế toán rà soát và gán thuế suất phù hợp trước khi vào sổ/HĐĐT.
   - **Dòng POS (`OMNI-DIFF-POS`):** Chỉ được tự xử lý khi bản chất là **làm tròn**; mọi khoản dương/lệch vượt `tolerance` phải qua bước kiểm tra.
   - **Đơn hủy/hoàn:** **Không thêm dòng diff vào hóa đơn gốc** (không chèn dòng `OMNI-DIFF` vào hóa đơn đã phát hành trước đó; nếu phát sinh điều chỉnh sau khi đã xuất hóa đơn gốc thì xử lý theo quy trình hóa đơn điều chỉnh).
   - **Ghi vết kiểm toán (Audit trail):** Khi duyệt/xử lý ngoại lệ `omni_tax_review_needed`, hệ thống phải ghi vết đầy đủ **nguyên nhân, người duyệt và thời điểm**.
   - **Nhãn dòng:** Nhãn dòng chênh lệch hiển thị **bằng tiếng Việt** (thay cho nhãn tiếng Anh `Price difference`), ví dụ `"Chênh lệch làm tròn đơn hàng"` / `"Chênh lệch giá trị đơn hàng"`.
   - **Ghi chú khung pháp lý kế toán:** TT 99/2025 thay TT200 từ 01/01/2026 — chờ kế toán khách xác nhận (tuân thủ Nghị định 123/2020, 70/2025).

### 3.1. Chờ kế toán khách xác nhận *(Chuyển qua Minh Hong, không chặn PR triển khai)*

1. **TT 99/2025 thay TT200 từ 01/01/2026 & TK 521:** Xác nhận cách hạch toán các khoản giảm trừ doanh thu (TK 521) theo Thông tư 99/2025/TT-BTC.
2. **Thuế suất 8% hết hạn 31/12/2026:** Xác nhận phương án/lộ trình xử lý thuế suất GTGT 8% khi hết hiệu lực sau ngày 31/12/2026.
3. **Voucher Shopee tài trợ:** Xác nhận voucher do Shopee tài trợ (`voucher_from_shopee` / `ads_voucher_discount`) có được giảm giá tính thuế GTGT trên hóa đơn hay không.

---

## 4. Tiêu chí nghiệm thu (Acceptance Criteria)

- **AC-104.1 (Đơn hủy/hoàn có `ads_voucher_discount`):** Khi parse đơn Shopee có `seller_return_refund != 0` và `buyer_payment_info.ads_voucher_discount != 0` (bao gồm cả `CANCELLED` và `COMPLETED` hoàn một phần), `order_total_adjustments()` phải tính đủ `shopee_voucher + shopee_coins_redeemed + ads_voucher_discount`; `amount_total` khớp tổng các dòng hàng/giảm giá/ship, **không** phát sinh dòng `OMNI-DIFF-NEG`/`POS`.
- **AC-104.2 (Đơn thường không hồi quy):** Với đơn có `seller_return_refund == 0` và `ads_voucher_discount != 0`, `order_total_adjustments()` tiếp tục dùng `order_income.voucher_from_shopee + order_income.coins`, **không** cộng trùng `ads_voucher_discount` (tổng adjustment không đổi so với trước).
- **AC-104.3 (Thuế & kiểm soát dòng `OMNI-DIFF` theo điều kiện LC):**
  - Mọi đơn có `|diff| > price_difference_tolerance` đều bị **chặn vào sổ (`draft`) và chặn phát hành HĐĐT**, gắn `omni_tax_review_needed = True`.
  - Đơn một thuế suất: dòng chênh lệch kế thừa thuế suất đó (`price_include=True`); đơn đa thuế suất: **không** tự gán thuế suất (`tax_ids = []`).
  - Dòng POS (`OMNI-DIFF-POS`) chỉ tự xử lý khi là làm tròn; đơn hủy/hoàn **không** thêm dòng diff vào hóa đơn gốc.
  - Nhãn dòng chênh lệch **bằng tiếng Việt**; khi duyệt ngoại lệ phải ghi vết **nguyên nhân, người duyệt và thời điểm**; tổng `order.amount_total` khớp `expected_total`.

---

## 5. Ca kiểm thử cho QA

| Mã TC | Kịch bản | Dữ liệu đầu vào | Kết quả mong đợi |
|---|---|---|---|
| **TC-104-01** | Đơn `CANCELLED` có `ads_voucher_discount` (case UAT `2612065H9K0VS5`) | `total_amount=482.681`, `seller_return_refund=-812.420`, `shopee_voucher=-136.142`, `ads_voucher_discount=-153.597` | `amount_total` sau parse = `772.420` (khớp hàng/giảm giá/ship); `0` dòng `OMNI-DIFF-NEG`. |
| **TC-104-02** | Đơn `COMPLETED` hoàn một phần (`seller_return_refund != 0`) có `ads_voucher_discount` (case `261129H0C6PUBK`) | `seller_return_refund=-229.000`, `shopee_voucher=-34.950`, `ads_voucher_discount=-54.250` | `shopee` adjustment = `89.200`; không phát sinh `OMNI-DIFF`. |
| **TC-104-03** | Đơn `COMPLETED` không hoàn (`seller_return_refund = 0`) có `ads_voucher_discount` (case `261127BYF4JE9T`) | `voucher_from_shopee=147.172`, `shopee_voucher=-69.478`, `ads_voucher_discount=-77.694` | `shopee` adjustment = `147.172` (không cộng trùng `77.694`); `0` dòng `OMNI-DIFF`. |
| **TC-104-04** | Đơn 1 thuế suất có `|diff| > tolerance` (`OMNI-DIFF-POS`) | Đơn thuế `8% Shopee Tax Included`, lệch `+500đ` (> tolerance `10đ`) | Dòng chênh lệch mang nhãn tiếng Việt, kế thừa thuế `8% (price_include=True)`, `omni_tax_review_needed=True`; hóa đơn giữ `draft`, **chặn cả vào sổ (`action_post()`) lẫn phát hành HĐĐT**. |
| **TC-104-05** | Đơn đa thuế suất có `|diff| > tolerance` | Đơn gồm 2 dòng hàng `8%` và `10%`, lệch `+500đ` | Dòng chênh lệch **không tự gán thuế suất** (`tax_ids = []`), `omni_tax_review_needed=True`, giữ `draft` và chặn vào sổ/HĐĐT; `order.amount_total` khớp `expected_total`. |
| **TC-104-06** | Dòng POS chỉ tự xử lý khi là làm tròn | Case A: lệch `+5đ` (làm tròn, `<= tolerance`); Case B: lệch `+500đ` (`> tolerance`) | Case A: tự xử lý làm tròn bình thường; Case B: không tự bỏ qua/vào sổ tự động, phải gắn cờ chờ duyệt & chặn vào sổ/HĐĐT. |
| **TC-104-07** | Đơn hủy/hoàn có hóa đơn gốc đã phát hành | Đơn đã có hóa đơn gốc, sau đó phát sinh hoàn/hủy có chênh lệch | **Không** thêm dòng `OMNI-DIFF` vào hóa đơn gốc; giữ nguyên hóa đơn gốc. |
| **TC-104-08** | Ghi vết duyệt ngoại lệ & nhãn tiếng Việt | Kế toán duyệt mở khóa ngoại lệ `omni_tax_review_needed` trên đơn lệch `> tolerance` | Hệ thống ghi vết đủ **nguyên nhân, người duyệt và thời điểm**; nhãn dòng chênh lệch trên đơn/hóa đơn hiển thị **tiếng Việt**. |

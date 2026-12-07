# Spec #106 (`UAT-20261207-04`): Ánh xạ N-1 (Nhiều listing/model Shopee → 1 SKU Odoo) & Tác động đẩy tồn kho

- **Mã UAT:** `UAT-20261207-04` (Đợt 3)
- **Issue:** `#106`
- **Module liên quan:** `omni_core` (`models/omni_external_mapping.py`, `models/omni_mapping_mixin.py`, `models/omni_store.py`, `models/omni_store_inventory.py`), `omni_shopee` (`models/omni_store_product.py`, `shopee_api.py`)
- **Mức độ:** Major
- **Trạng thái:** **Đã duyệt — Minh Hong 07/12/2026** (Chốt **Phương án P1** theo kết luận kiến trúc của **SA**)
- **Người lập:** Omni-FC (07/12/2026)

---

## 1. Bối cảnh & Bằng chứng UAT

### 1.1. Hiện tượng trên `omni_uat` (`db7be85`)
- Trong UAT-1.4, **7 job** `_omni_create_order_from_input` bị `failed` với lỗi:
  `OmniError: Record ... already mapped to external code ... on store Shopee UAT Store, cannot map to ...`
- Nguyên nhân nghiệp vụ thực tế của shop: cùng 1 sản phẩm vật lý trong kho Odoo (ví dụ SKU `42559`, `42551`, `98144`) được đăng bán trên **nhiều listing/model Shopee khác nhau** trong cùng 1 shop (ví dụ: listing thường + listing livestream / flash sale / quà tặng).

### 1.2. Nguyên nhân gốc trong code
1. Tại `omni_core/models/omni_store.py:480-503`, `_omni_find_product(code, sku)`:
   - Tìm `omni.external.mapping` theo `(store_id, 'product.product', code)` → không thấy (vì `code` là của listing mới).
   - Tìm `product.product` theo `default_code = sku` → thấy đúng 1 bản ghi.
   - Gọi `products._omni_create_mapping(self, code=code_str, reference=sku)` (`line 500`).
2. Tại `omni_core/models/omni_mapping_mixin.py:97-111`, `_omni_create_mapping()` kiểm tra `existing_by_res` theo `(store_id, res_model, res_id)` và ném `OmniError` nếu `existing_by_res.code != code_str`.
3. Tại `omni_core/models/omni_external_mapping.py:69-81`, có 3 `UniqueIndex`:
   - `_code_uniq`: `(store_id, res_model, code)` — 1 mã sàn chỉ trỏ về 1 bản ghi Odoo.
   - `_res_uniq`: `(store_id, res_model, res_id)` — **chặn 1 sản phẩm Odoo có >1 mapping trên cùng store**.
   - `_reference_uniq`: `(store_id, res_model, reference) WHERE ... res_model = 'product.product'` — **chặn 2 mapping trên cùng store dùng chung `reference` (SKU)**.
4. Tại `omni_core/models/omni_store_inventory.py:458-502`, `_omni_inventory_payload(rows)` duyệt `omni_inventory_queue` (keyed by `(store_id, product_id)`) và gọi `product._omni_to_external(self)` — vốn chỉ trả về **1 `code` duy nhất** (`limit=1`).

---

## 2. Phân tích phương án N-1

### 2.1. Các phương án thiết kế ánh xạ

| Phương án | Mô tả | Ưu điểm | Nhược điểm / Rủi ro |
|---|---|---|---|
| **P1 (Đề xuất):** Nới ràng buộc thành N-1 trên `omni.external.mapping` cho `product.product` (và `product.template`) | Giữ nguyên `_code_uniq` `(store_id, res_model, code)` (đảm bảo 1 listing/model sàn chỉ vào đúng 1 SP Odoo). Gỡ hoặc thu hẹp `_res_uniq` & `_reference_uniq` cho `product.product` / `product.template` (chỉ giữ 1-1 cho `sale.order`, `stock.location`, v.v.). Thêm helper `_omni_to_externals(store)` trả về **list** các `code` của cùng 1 SP. | Giải quyết triệt để cả nhập đơn, import sản phẩm và đẩy tồn kho trên 1 bảng ánh xạ thống nhất; không tạo model mới; không làm hỏng dữ liệu mapping 1-1 đã có. | Phải cập nhật `_omni_inventory_payload()` và `_omni_inventory_apply()` để 1 `product_id` đẩy được tới N `code`; cần kiểm tra kỹ `product.template` parent mapping khi N listing khác `item_id` cùng trỏ về 1 `product.product`. |
| **P2:** Giữ `omni.external.mapping` 1-1 làm mapping chính + thêm bảng phụ `omni.external.mapping.alias` (hoặc cột `is_primary`) | Mapping đầu tiên nằm ở bảng chính; các listing phụ lưu ở bảng alias hoặc đánh dấu `is_primary=False`. | Hạn chế chạm vào các unique index cũ nếu dùng bảng phụ. | Nhân đôi logic tìm kiếm ở `_omni_find_product`, `reconcile`, `import_products`, `inventory_export`; dễ lệch dữ liệu khi xóa/sửa mapping; tăng độ phức tạp bảo trì. |
| **P3:** Không tạo mapping khi khớp theo SKU lần 2 (chỉ fallback đọc `default_code`) | Nếu `existing_by_res` đã tồn tại, `_omni_find_product` vẫn trả về `product` để tạo đơn mà không ghi `omni.external.mapping` thứ 2. | Thay đổi rất nhỏ, đơn hàng về ngay được. | **Không đẩy được tồn kho** cho listing livestream/quà tặng (nguy cơ oversell nghiêm trọng trên sàn); mỗi lần sync đơn lại phải query `default_code`, nếu đổi SKU trên sàn sẽ mất dấu vết mapping. |

---

## 3. Phân tích tác động lên các luồng nghiệp vụ

### 3.1. Đẩy tồn kho (`update_stock`) — *Cần lưu ý nhạy cảm (ghi nhận/đẩy tồn kho)*
- **Câu hỏi nghiệp vụ:** Khi 1 `product.product` (ví dụ SKU `42559`, tồn kho thực tế `free_qty = 50`) được map tới 2 listing Shopee (`item_A` thường, `item_B` livestream), khi đẩy tồn kho thì đẩy **cùng số tồn (`50` cho cả `item_A` và `item_B`)** hay **chia tồn**?
- **Phân tích & Đề xuất:**
  - **Đẩy cùng số tồn (`50` cho cả N listing)** theo mô hình **Shared Inventory Pool**:
    - Trong thực tế vận hành kho tại Odoo, `item_A` và `item_B` dùng chung 1 tồn kho vật lý tại `WH/Stock`. Khi có đơn từ `item_A` (bán 2 cái) hoặc `item_B` (bán 3 cái), Odoo trừ tồn chung còn `45`, rồi đẩy `45` lên cả `item_A` và `item_B`.
    - Nếu **chia tồn** (ví dụ 25/25), khi livestream kết thúc mà `item_B` bán không hết, `item_A` bị "hết hàng ảo" trên sàn; ngoài ra Odoo không có cơ chế chia tỷ lệ theo từng listing và sẽ phức tạp hóa `omni_inventory_queue` không cần thiết.
  - **Tác động kỹ thuật trên `omni_inventory_queue` & `_omni_inventory_apply`:**
    - Hiện tại `omni_inventory_queue` có unique key `(store_id, product_id)` và `_omni_inventory_payload()` dùng `data[code]` + `rows_by_code[code] = row`.
    - Khi 1 `product_id` có N `code` (`code_1, code_2, ...`):
      1. `_omni_inventory_payload()` mở rộng `1 row -> N entries` trong `data` (mỗi `code_i` nhận cùng `qty`).
      2. Trong `_omni_inventory_apply()`: **chỉ `row.unlink()`** khi **tất cả** `code_i` của `row` đều có trạng thái `delivered` hoặc `refused` (và `revision` không đổi). Nếu có ít nhất 1 `code_i` bị `failed` (lỗi mạng/429), cần `defer` `row` (hoặc ghi nhận phần chưa gửi) để retry không làm mất cập nhật cho listing bị lỗi; các `code_i` đã `refused` (ví dụ listing đã bị xóa trên sàn) được đưa vào `_omni_inventory_alert_refused()`.

### 3.2. Import sản phẩm (`_shopee_import_products_page_job`)
- Khi import catalog từ Shopee:
  - Listing 1 (`item_1-model_1`, SKU `42559`) đã map vào `product.product(X)`.
  - Listing 2 (`item_2-model_2`, SKU `42559`) khi import sẽ khớp `default_code = '42559'` → tạo thêm `omni.external.mapping` cho `item_2-model_2` trỏ về cùng `product.product(X)`.
  - Lưu ý `product.template` (`parent_id`): `item_1` và `item_2` có `template_code` khác nhau trên Shopee nhưng cùng trỏ về `product.product(X).product_tmpl_id`. Vì vậy `_res_uniq` và `_reference_uniq` nếu nới cho `product.product` thì cũng phải nới tương ứng cho `product.template` (hoặc cho phép N `item_id` → 1 `product.template`), đồng thời giữ `_code_uniq` `(store_id, res_model, code)`.
  - Kiểm tra `_check_omni_reference_conflict` (`omni_store.py:466-478`): hàm này kiểm tra cùng `reference` (SKU) nhưng khác `parent_code` thì ném `OmniProductNotFound`. Khi cho phép nhiều listing dùng chung SKU, cần điều chỉnh logic này để không chặn nhầm các listing hợp lệ dùng chung 1 `product.product` (chỉ chặn khi cùng `reference` mà trỏ vào 2 `product.product` **khác nhau** trong Odoo nếu muốn giữ tính nhất quán SKU).

### 3.3. Reconcile & Tìm sản phẩm khi nhập đơn
- Khi nhập đơn (`_omni_create_order_from_input` → `_omni_find_product(code, sku)`):
  1. Ưu tiên tìm theo `code` (`item_id-model_id`) trong `omni.external.mapping` → thấy ngay `product.product`.
  2. Nếu chưa có mapping cho `code`, tìm `product.product` theo `default_code = sku`. Nếu khớp duy nhất 1 `product.product`, tạo `omni.external.mapping` mới cho `(store_id, 'product.product', code)` trỏ về `product.product` đó (không lỗi dù `product.product` đã có mapping cho `code` khác).
- Các luồng khác đọc mapping đơn hàng (`sale.order`), kho (`stock.location`), thuộc tính (`product.attribute`) **vẫn giữ nguyên 1-1**.

---

## 4. Quyết định chốt & Ràng buộc SA (Đã duyệt — Minh Hong 07/12/2026)

1. **Phương án chốt:** **Phương án P1** (Nới N-1 trên `omni.external.mapping` cho `product.product` & `product.template`, kết hợp đẩy cùng số tồn `free_qty` cho tất cả N listing).
2. **Các ràng buộc kiến trúc & an toàn dữ liệu của SA (bắt buộc tuân thủ khi triển khai):**
   - **1-N mapping phạm vi giới hạn:** 1 sản phẩm Odoo (`product.product` / `product.template`) map được N listing Shopee; giữ nguyên `_code_uniq` `(store_id, res_model, code)`. Các model khác (`sale.order`, `stock.location`, `product.attribute`, `product.attribute.value`) giữ nguyên ràng buộc 1-1.
   - **Đẩy tồn kho đồng nhất:** Đẩy cùng `free_qty` cho mọi `code` listing đang map tới `product.product` đó (Shared Inventory Pool).
   - **Kiểm tra xung đột SKU (`_omni_check_reference_conflict`):** So sánh theo `res_id` — cho phép nhiều `item_id` Shopee cùng `reference` (SKU) nếu trỏ về cùng 1 `res_id`, chỉ báo xung đột khi trỏ về 2 `product.product` khác nhau trong Odoo.
   - **An toàn queue tồn kho (`omni_inventory_queue`):** Chỉ xóa (`unlink()`) dòng queue khi **mọi** `code` của `product_id` đều đã ở trạng thái `delivered` hoặc `refused` (và `revision` không đổi); nếu có bất kỳ `code` nào `failed` thì giữ row và `defer` để retry.

---

## 5. Tiêu chí nghiệm thu (Acceptance Criteria)

- **AC-106.1 (Nhập đơn đa listing cùng SKU):** Khi 2 listing Shopee khác nhau (`code_A`, `code_B`) dùng chung 1 `sku` khớp với 1 `product.product` duy nhất trong Odoo, cả 2 đơn hàng từ `code_A` và `code_B` đều tạo được `sale.order` thành công, tạo đủ 2 bản ghi `omni.external.mapping` trỏ về cùng `product.product`, **không** phát sinh `OmniError: Record ... already mapped`.
- **AC-106.2 (Import sản phẩm đa listing cùng SKU):** Chạy import sản phẩm Shopee có 2 `item_id` khác nhau nhưng cùng `item_sku` (đã tồn tại `default_code` trong Odoo) hoàn tất không rollback batch, cả 2 `code` đều được ánh xạ về đúng `product.product`.
- **AC-106.3 (Giữ nguyên 1-1 cho các model khác & `_code_uniq`):** Không thể tạo 2 mapping có cùng `(store_id, res_model, code)`; các model `sale.order`, `stock.location`, `product.attribute`, `product.attribute.value` vẫn giữ ràng buộc 1-1.
- **AC-106.4 (Đẩy tồn kho N-1):** Khi tồn kho của `product.product` thay đổi (ví dụ `free_qty = 20`), hệ thống đẩy `qty = 20` lên **tất cả** các `code` Shopee đang map tới `product.product` đó. Nếu `code_A` thành công và `code_B` lỗi tạm thời (429/timeout), queue row được giữ lại để retry chứ không bị xóa mất.

---

## 6. Ca kiểm thử cho QA

| Mã TC | Kịch bản | Điều kiện / Đầu vào | Kết quả mong đợi |
|---|---|---|---|
| **TC-106-01** | Nhập đơn từ listing thứ 2 dùng chung SKU (case UAT `42559`) | `product.product` SKU `42559` đã map `code_1`; nhận đơn mới từ `code_2` có `sku = '42559'` | Tạo `sale.order` thành công với đúng SP `42559`; có 2 mapping (`code_1`, `code_2`) cùng `res_id`. |
| **TC-106-02** | Import catalog Shopee có 2 listing cùng SKU | Payload Shopee gồm `item_101` (SKU `42551`) và `item_102` (SKU `42551`) | Import pass, không rollback page; cả `item_101` và `item_102` trỏ về cùng 1 `product.product`. |
| **TC-106-03** | Đẩy tồn kho cho SP có 2 listing mapping | `product.product` SKU `42559` map `code_1` & `code_2`; tồn thay đổi thành `15` | `update_stock` được gọi cho **cả** `code_1` (`15`) và `code_2` (`15`). |
| **TC-106-04** | Đẩy tồn kho khi 1 listing lỗi tạm thời, 1 listing thành công | `code_1` trả `delivered`, `code_2` trả `failed` (HTTP 429) | `omni.inventory.queue` row của SP không bị `unlink()`, `attempts` tăng và được `defer` để retry. |
| **TC-106-05** | Kiểm tra âm tính: 1 `code` map cho 2 SP khác nhau | Cố tạo mapping `code_1` cho `product_B` khi `code_1` đã map `product_A` | Bị chặn `OmniError` (vi phạm `_code_uniq`). |
| **TC-106-06** | Kiểm tra âm tính: 2 SP Odoo trùng `default_code` | Có 2 `product.product` cùng `default_code = '98144'`, nhận đơn từ `code_new` | `_omni_find_product` trả `None` (không đoán bừa), đẩy vào held/pending để xử lý thủ công như hiện hành. |

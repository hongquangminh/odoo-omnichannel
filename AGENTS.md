# Quy ước cho agent làm việc trên repo này

Rút gọn từ nguyên tắc "ladder" của Ponytail (github.com/DietrichGebert/ponytail, MIT), áp dụng cho TC (implementer), QA và SA (reviewer).

## Phiên bản đích và nền tảng

- Chỉ nhắm **Odoo 20**; không viết code tương thích ngược Odoo 19.
- Giữ chạy được trên **Community**: không thêm `depends` vào module Enterprise (OEEL). Tương tác tuỳ chọn với module EE (ví dụ `sale_shopee`) chỉ qua kiểm tra registry (`'shopee.shop' in self.env`), kèm test chạy được khi không có module đó. CI chạy image Community.
- Được đọc code Enterprise để đối chiếu, nhưng không chép code OEEL vào repo hay tài liệu.

## Trước khi viết code mới (TC)

Dừng ở bậc đầu tiên còn dùng được, theo thứ tự:

1. Tính năng này có thực sự cần tồn tại không, hay brief/spec đã đủ mà không cần?
2. Repo đã có sẵn chưa (`omni_core`, `omni_shopee`, module khác)? Tái dùng thay vì viết lại.
3. Thư viện chuẩn / API có sẵn của Odoo 20 làm được không?
4. Có field hoặc hook có sẵn của Odoo (`sale.order`, `stock.move`, `account.move`...) có thể kế thừa thay vì tạo model mới không?
5. Chỉ khi hết các bậc trên mới viết code mới — viết đúng mức tối thiểu để đúng brief/spec, không thêm bất cứ gì brief không yêu cầu.

Lazy về giải pháp, không lazy về việc đọc hiểu: phải đọc code vùng bị đổi và luồng thực tế (bao gồm R/ cho phần shopee_return, P/ cho shopee_payment — không bao giờ đọc `A/` hay `integration/`) trước khi chọn bậc.

**Không bao giờ cắt bớt:** validate ở biên tin cậy (webhook, input Shopee), xử lý mất dữ liệu, bảo mật (không để lộ token/secret ra log hay traceback — xem tiền lệ trong README), và các bảo đảm nghiệp vụ đã liệt kê trong `docs/GUARANTEES.md`.

Logic có rẽ nhánh, vòng lặp, liên quan tiền hoặc bảo mật: để lại ít nhất 1 test nhỏ, viết test fail trước khi sửa và pass sau khi sửa (không tự chỉnh số kỳ vọng cho khớp kết quả — gặp sai lệch thì dừng và báo cáo).

Khi thêm test Odoo, phải chạy trên DB sạch, đọc số thực tế ở `odoo.tests.stats` và nâng `min_tests` tương ứng trong `.github/workflows/ci.yml` (kể cả job cài riêng `omni_core`). Không hạ cổng log để che test bị mất hoặc không chạy. Thống kê Odoo 20 tính cả `setUpClass` và `tearDownClass`.

Mỗi báo cáo/PR kết thúc bằng: đã bỏ qua gì, chưa kiểm tra gì, rủi ro nào người đọc cần biết.

## Checklist review (QA từng task, SA toàn branch)

- Bug thật: test có thật sự chứng minh hành vi đúng, hay chỉ chứng minh code chạy không lỗi?
- Bảo mật: token/secret có lọt vào log, traceback, hay response không?
- Tải thực tế: hành vi có đúng khi nhiều record / đơn hàng, không chỉ case đơn lẻ trong test?
- Test thiếu: logic rẽ nhánh, tiền, bảo mật có test tương ứng chưa?
- Thừa: có field, method, hay abstraction nào brief không yêu cầu không?
- Mỗi phát hiện ghi: code đang làm gì, vấn đề là gì, cách sửa, bỏ qua thì hậu quả gì.

SA dùng thêm góc nhìn toàn repo khi làm cross-review: lập bản đồ entry point / luồng dữ liệu trước, xếp hạng vấn đề theo mức ưu tiên thay vì liệt kê rời rạc.

## Ngôn ngữ nguồn và bản dịch

- Chuỗi người dùng thấy trong Python, XML và mô tả module dùng tiếng Anh làm nguồn.
  Thông báo Python dùng `self.env._()`; hằng số hoặc mã thuần Python dùng
  `LazyTranslate(__name__)` và được dịch bằng môi trường của bên gọi khi hiển thị.
- Dùng tham số có tên khi thông báo có nhiều tham số; không nội suy trước khi dịch.
  Log kỹ thuật dùng tiếng Anh, không cần đưa vào bản dịch.
- Khi thêm hoặc sửa chuỗi, xuất lại `i18n/<module>.pot` bằng `odoo i18n export`
  trên DB đã cài/cập nhật module, cập nhật đầy đủ `i18n/vi.po`, giữ nguyên placeholder.
  Không dùng chuỗi dịch làm khoá nghiệp vụ; khi tìm cảnh báo cũ phải xét các ngôn ngữ đang bật.
- Chạy `.github/scripts/check_i18n.py`, test nghiệm thu `omni_i18n` với `lang=vi_VN`,
  và bộ test module trên DB sạch. Nâng cổng số test theo thống kê thực tế.

## Merge gate (added 2026-12-02)

A PR may be merged only when all of the following hold, even with manual approval:
1. CI is green on all 6 jobs for the exact head SHA.
2. An independent QA run PASSed on that same SHA (report with test count and exit code).
3. Every blocking review item from DevOps / SA / DA is closed with a commit that proves it.
4. No in-flight fix plan covers the same scope.
5. Manual approval is present when the PR touches `.github/workflows/`, deletes more than 500 lines, or carries `manual-merge` / `do-not-merge` / `breaking`.
6. After merge: CI on `main` is green and the merged tree matches the PR.

DevOps must comment `BLOCKED: unresolved blocking review item <n>` instead of merging when item 3 fails.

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

Lazy về giải pháp, không lazy về việc đọc hiểu: đọc code vùng bị đổi và luồng thực tế trước khi chọn bậc. Xem `omni_shopee_return/` cho luồng trả hàng và `omni_shopee_payment/` cho luồng thanh toán.

**Không bao giờ cắt bớt:** validate ở biên tin cậy (webhook, input Shopee), xử lý mất dữ liệu, bảo mật (không để lộ token/secret ra log hay traceback — xem tiền lệ trong README), và các bảo đảm nghiệp vụ đã liệt kê trong `docs/GUARANTEES.md`.

Logic có rẽ nhánh, vòng lặp, liên quan tiền hoặc bảo mật: để lại ít nhất 1 test nhỏ, viết test fail trước khi sửa và pass sau khi sửa (không tự chỉnh số kỳ vọng cho khớp kết quả — gặp sai lệch thì dừng và báo cáo).

Khi thêm test Odoo, chạy trên DB sạch và kiểm tra `odoo.tests.stats`. PR tính năng không sửa tay `.github/min_tests.json`: CI vẫn chặn khi số test thực chạy thấp hơn sàn. Sau CI xanh trên `main`, job ratchet nâng sàn qua một PR bảo trì, dùng số nhỏ hơn giữa hai job có `omni_core`. Thống kê Odoo 20 tính cả `setUpClass` và `tearDownClass`. Không hạ sàn để che test bị mất hoặc không chạy.

Để bật job ratchet, tạo environment `test-floor-ratchet` giới hạn riêng nhánh `main`, rồi cấu hình environment secret `TEST_FLOOR_RATCHET_TOKEN` (không dùng repository secret) cho bot giới hạn ở repo này với quyền Contents: write và Pull requests: write (ví dụ fine-grained PAT của tài khoản bot). Token riêng giúp PR bảo trì tự chạy CI. Bật Allow auto-merge và đặt các check Odoo CI bắt buộc và yêu cầu nhánh PR cập nhật với `main` để PR bảo trì tự merge sau khi xanh; không cấp quyền bỏ qua bảo vệ nhánh. Khi chưa có secret, CI chỉ kiểm tra và hiển thị phần tăng sàn, không ghi lên GitHub.

Mỗi báo cáo/PR kết thúc bằng: đã bỏ qua gì, chưa kiểm tra gì, rủi ro nào người đọc cần biết.

Chạy `pre-commit install --hook-type pre-commit --hook-type commit-msg` để bật kiểm tra mã nguồn và định dạng tiêu đề commit.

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

## Quy ước tiêu đề PR và commit

- Dùng Conventional Commits cho tiêu đề PR, tiêu đề commit và tiêu đề commit squash khi merge. Định dạng `<type>: <mô tả ngắn>` hoặc `<type>(<scope>): <mô tả ngắn>`.
- Dùng `feat:` cho tính năng, `fix:` cho sửa lỗi, `chore:` cho bảo trì, `test:` cho thay đổi test và `docs:` cho tài liệu.
- Ví dụ `fix(core): batch inventory mapping lookups` và `docs: document commit rules`. Khi squash merge, giữ tiêu đề PR đã theo định dạng này.

## Merge gate (added 2026-12-02)

A PR may be merged only when all of the following hold, even with manual approval:

1. CI is green on all **6/6 required jobs** (`SUCCESS`) for the exact head SHA: `Detect documentation-only change`, `lint`, the three `Tests (...)` jobs and `Upgrade (legacy inventory jobs)`. Any PR that changes code, or whose docs-only status is not proven at that head SHA, must show 6/6. A skipped job never counts as green for such a PR. Match the CI run to the PR head SHA. The workflow checks out GitHub’s synthetic merge commit, whose second parent is that head.
2. An independent QA run PASSed on that same head SHA, unless the PR is docs-only.
3. Every blocking review item from DevOps / SA / DA is closed with a commit that proves the fix at the current head SHA. CI being green or a manual approval does not substitute for that proof.
4. No in-flight fix plan covers the same scope.

**Docs-only exception.** Only the four test/upgrade jobs — the three `Tests (...)` jobs and `Upgrade (legacy inventory jobs)` — may be skipped, recorded as `N/A (skipped)`. That requires, at the same head SHA, that `Detect documentation-only change` succeeded with `docs_only=true`, that `lint` succeeded, and that the PR touches no code and no `.github/workflows/`. When all of that holds, items 1 (per this CI docs-only rule), 3 and 4 apply and the QA line is recorded as `N/A (docs-only)`. If any part does not hold, the PR is treated as a code PR and needs 6/6.

**Before merging.** Immediately before merging, re-read the head SHA and PR state, the CI status at that head, and every review and blocking comment — a new blocking review can appear even when the head SHA has not changed. The PR must be `OPEN`, not `Draft`, target `main`, and be `MERGEABLE` with `CLEAN` merge status. If the head SHA changed since the review, review again from scratch. Merge with `--match-head-commit <reviewed SHA>` so GitHub rejects a changed head. Never enable GitHub auto-merge: it can merge before the independent QA check and the work log are verified.

**Manual approval is required** when the PR touches `.github/workflows/` or CI/CD permissions or security, touches `AGENTS.md` or `CLAUDE.md` (including this Merge gate section), deletes more than 500 lines of production code, or carries `manual-merge`, `do-not-merge` or `breaking`. DevOps never auto-merges those, even when the PR qualifies as docs-only. Production code means every file outside any `tests/` directory and outside `docs/`, excluding `*.md` files.

**When a blocking item is open**, DevOps comments `BLOCKED: unresolved blocking review item <n>` with the missing evidence and does not merge. Items are numbered and kept stable across reviews; an item without a number gets one plus a link to the original comment.

**After merging** (not a pre-merge condition): verify the PR is `MERGED`, record the merge commit on `main`, and compare the tree of that merge commit with the expected tree built by applying the reviewed head PR's changes onto the merge commit's first parent (`<merge_commit>^1`). Record both tree SHAs and the comparison result — match or mismatch — and state it if they differ. Then report the CI run on `main` per job.

## Cổng quét dữ liệu thật (GATE-01)

Mọi PR thêm test, fixture, tài liệu hoặc bản dịch phải chạy `.github/scripts/scan_real_data.py` trước khi báo "đã quét". Script so **chỉ các dòng thêm vào** của diff với literal của codebase tham chiếu riêng tư (hệ thống thật mà module được port từ đó), theo hai tập:

- **Tập A (định danh):** chuỗi dạng định danh (từ 12 ký tự `[A-Za-z0-9_-]`, có ít nhất một chữ số) có trong cả diff và nguồn; mọi số từ 15 chữ số không bắt đầu bằng tiền tố giả lập `990101` (mã đơn, mã giao dịch). Tên shop không tự bắt được: đưa vào `--deny-file`.
- **Tập B (số liệu ví):** số từ 4 chữ số (trừ danh sách tầm thường) có trong cả diff và nguồn (số tiền, số dư, mã tham chiếu nội bộ), cộng mọi giá trị trong `--deny-file`.

Cách chạy (nguồn tham chiếu nằm ngoài repo, không bao giờ commit):

```bash
export OMNI_REAL_DATA_REPO=<đường dẫn repo nguồn> OMNI_REAL_DATA_REV=<commit>
export OMNI_REAL_DATA_PATTERN='(^|/)integration_shopee_(wallet|invoice|payment)/.*\.py$'   # file nguồn cần đọc
python3 .github/scripts/scan_real_data.py --base origin/main            # diff base...HEAD
python3 .github/scripts/scan_real_data.py --worktree                    # thay đổi chưa commit
```

Tuỳ chọn: `--deny-file` (giá trị thật cấm, đặt ngoài repo), `--allow-file` (false positive đã duyệt), `--all-identifiers` (bỏ điều kiện có chữ số, dùng cho diff sửa nhỏ), `--show-values` (chỉ trên terminal máy mình).

- Exit `0` sạch; `1` có dữ liệu thật; `2` **không chạy được** (thiếu nguồn, base sai) — không bao giờ coi `2` là sạch.
- Đầu ra che giá trị (2 ký tự đầu, độ dài, sha1) vì kết quả được dán vào PR. Không dán giá trị thật vào PR, issue hay báo cáo (xem `SECURITY.md`).
- Báo cáo ghi: base, commit nguồn, số dòng đã quét, số hit từng tập. Bản quét hẹp hơn (tự viết lại, bỏ tập A hoặc B) không thay được script này; muốn đổi phạm vi thì sửa script trong PR có duyệt, đừng xoá.
- Test của script: `python3 .github/scripts/test_scan_real_data.py`.

## Code Review Rules

Every reviewer, human or agent, checks these groups and names the group in each finding. Security is a separate pass that follows `SECURITY.md`.

| Group | What to check |
| --- | --- |
| Business logic | Wrong workflow, wrong transaction state, wrong accounting effect |
| Odoo ORM | N+1 queries, loops over search, wrong API use (`write` vs `sudo`, computed fields, prefetch) |
| Multi-company | Cross-company leakage, wrong `company_id`, missing company filter |
| Data integrity | Duplicates, lost writes, partial transactions, missing constraints |
| API integration | Timeout, retry and backoff, rate limit, idempotency, pagination, error mapping |
| Concurrency | Race conditions, missing or misordered locks, `NOWAIT` handling |
| Compatibility | Breaking changes, migrations, version bump, upgrade path |
| Automated testing | Missing tests for important business rules, tests that only pass with mocks |
| Architecture | Violates agreed module boundaries and layering, core left untouched |
| Acceptance criteria | Matches the GitHub issue; when context is missing, say so instead of guessing |

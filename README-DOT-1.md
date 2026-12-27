# Git 1 Click — đợt 1: lõi Git

Đợt này chưa có giao diện. Đây là lõi mà giao diện slate ở đợt 2 sẽ gọi.

## File

- `git_core.py` — trạng thái repo, cổng khóa repo dở dang, fetch/pull/push, commit, chỉ lưu trên máy, lịch sử, link GitHub, thêm `.gitignore`, quản lý thao tác đang chạy để hỏi lại khi đóng app.
- `safety.py` — quét tên file, thư mục cấm, file lớn, key trong nội dung, dấu conflict, danh sách bỏ qua báo nhầm từng chỗ.
- `tests/test_git_core.py` — 53 test trên repo tạm và remote bare giả lập. Không test luồng ghi nào chạy trên repo thật.

## Điểm đã chốt và đã code

- Lệch hai hướng: khóa cứng, không tự merge, không force push.
- Fetch/push/pull chạy `--progress`, không giới hạn tổng thời gian. Chỉ dừng khi 120 giây không có tiến triển, hoặc khi bấm Hủy. Đóng app giữa lúc push phải hỏi lại.
- Fetch lỗi mạng: có đường **Chỉ lưu trên máy** riêng, bắt xác nhận cảnh báo lệch hai hướng.
- Quét key chỉ khớp đúng định dạng và đủ độ dài. Bỏ qua báo nhầm theo từng chỗ, sau xác nhận, không lưu giá trị key.
- Markdown chỉ có dòng `=======` không bị chặn. Conflict chỉ chặn khi có cả `<<<<<<<` và `>>>>>>>`.
- `index.lock` còn sót: hiện hướng dẫn gỡ an toàn, app không tự xóa lock.
- Quét cả commit sắp đẩy, kể cả bí mật thêm rồi xóa ở commit sau.
- Kéo fast-forward được khi có file sửa không chồng lấn, không ghi đè file bị ignore như `.env`.
- Push lỗi sau commit báo **Đã lưu trên máy, chưa lên GitHub**; bấm lại chỉ push. Branch mới dùng `push -u`.
- Git không bao giờ chờ mật khẩu: `GIT_TERMINAL_PROMPT=0`, askpass từ chối ngay, SSH `BatchMode`.

## Chạy test

```bash
python3 -m unittest discover -s tests -v
```

Test push thật lâu hơn 120 giây bị bỏ qua mặc định vì nó chạy hơn 2 phút. Chạy riêng bằng:

```bash
GIT1CLICK_LONG_TEST=1 python3 -m unittest \
  tests.test_git_core.GitCoreTest.test_push_longer_than_120_seconds_succeeds_with_progress -v
```

Kết quả nghiệm thu ngày 2026-12-26: bộ thường 52 test qua, 1 test dài bỏ qua; test dài chạy riêng qua trong 127 giây với tiến triển liên tục. Tổng 53 tình huống đều qua.

Bản sửa đợt 1 theo review của Duck, mỗi lỗi có test tái hiện riêng:

- Quét commit sắp đẩy theo từng cặp (commit, đường dẫn, blob) bằng `diff-tree -r --root -m --no-renames` cho từng commit, không dựa vào `rev-list --objects`.
- Blob quá lớn để quét nội dung thì cảnh báo chưa quét hết. `diff-tree`/`cat-file` lỗi thì chặn đẩy, không bỏ qua.
- Upstream đã cấu hình nhưng ref chưa tồn tại (clone repo trống) được coi như chưa có upstream, đẩy lần đầu bằng `push -u`.
- Commit được sau `git rm`/`git mv`; mọi pathspec dùng `--literal-pathspecs`.
- `git status` lỗi thì badge **Cần xử lý** và khóa ghi.
- Chặn `*.env` trừ file mẫu; nhận header `ENCRYPTED PRIVATE KEY` và `PGP PRIVATE KEY BLOCK`.
- File mới đã stage nhưng chưa từng commit không bị coi là tracked, kèm hướng dẫn bỏ stage an toàn.
- Commit/merge không bị giết sau 30 giây; chạy tới khi xong hoặc người dùng hủy.

## Chưa làm ở đợt 1

- Giao diện CustomTkinter slate, thẻ project, panel xem trước cạnh nút Đẩy, nút Hủy và hộp thoại hỏi khi đóng app trên giao diện thật.
- Tạo repo GitHub mới / gắn `origin` cho repo chưa có remote bằng `gh`.
- Script cài đặt và biểu tượng menu ứng dụng.

Bản sửa tiếp theo, mỗi lỗi một test tái hiện:

- Không `git add` lại file đã stage xóa (`git rm --cached`), kể cả khi file còn trên máy và đang bị ignore.
- Bỏ qua gitlink mode `160000` khi quét blob. Repo lồng chưa được theo dõi bị chặn trước khi stage, giải thích rõ và không để lại gì trong index.
- Quét commit merge chỉ bỏ qua file trùng cả đường dẫn lẫn blob với bản đã có trên upstream; cùng đường dẫn nhưng blob khác vẫn bị quét và chặn.
- Có `.git` nhưng Git không đọc được thì hiện **Cần xử lý** và khóa ghi.
- Repo chưa có commit nào thì hướng dẫn bỏ stage bằng `git rm --cached -- <file>`.

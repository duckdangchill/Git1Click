# Git 1 Click — đợt 3: tạo/gắn repo GitHub

## Project chưa có Git

Nút **Đưa project này lên GitHub** mở hộp thoại: tên repo tự điền từ tên
thư mục, công tắc Private/Public mặc định Private, xem trước số file sẽ
đưa lên, file bị loại bởi `.gitignore` đề xuất và các dòng `.gitignore`
sẽ thêm. App nhận diện dấu hiệu Node (`package.json`) và Python
(`pyproject.toml`, `requirements.txt`, `setup.py`, `Pipfile`) để đề xuất
`.gitignore`, không ghi đè dòng đã có.

Thứ tự bắt buộc: kiểm tra tên repo hợp lệ, kiểm tra `gh` và đăng nhập,
kiểm tra tên repo còn trống, kiểm tra tên/email Git, quét an toàn toàn bộ
file sẽ đưa lên — rồi mới `git init -b main`, ghi `.gitignore`, tạo commit
đầu, tạo repo GitHub, gắn `origin`, push. Tên trùng, chưa đăng nhập hoặc
key nằm trong code đều dừng trước khi chạm vào thư mục.

## Repo có Git nhưng chưa có origin

Nút **Gắn GitHub & Đẩy lên** cho hai đường:

- **Tạo repo GitHub mới**: Private mặc định, kiểm tra `gh`/đăng nhập/tên
  trống trước, quét toàn bộ lịch sử sắp đẩy, commit thay đổi nếu có, tạo
  repo, gắn `origin`, `push -u`. Lịch sử local giữ nguyên.
- **Gắn repo GitHub đã có**: dán link, app kiểm tra link thuộc GitHub,
  `ls-remote` và kéo thử lịch sử repo đích về ref tạm để kiểm tra hai
  lịch sử có liên quan không, trước khi gắn `origin`. Lịch sử lạ bị khóa
  cứng, không force push, không tự merge. Repo đích rỗng thì gắn và đẩy
  luôn; repo đích có bản mới cùng lịch sử thì gắn xong báo kéo về trước.

Bước nào lỗi giữa chừng, log ghi rõ đã làm tới đâu. App không xóa repo,
không gỡ `origin` hộ, không nhận mật khẩu/token — đăng nhập bằng
`gh auth login` trong terminal.

## Test

Test dùng `gh` giả lập và remote bare trên máy: tạo repo Private mặc
định, tên trùng dừng trước init, chưa đăng nhập dừng trước khi chạm thư
mục, key trong code chặn trước init, `.gitignore` cũ không bị ghi đè, tạo
repo cho repo có sẵn giữ lịch sử, gắn repo rỗng đẩy được, lịch sử lạ bị
chặn và ref tạm được dọn sạch. Chưa tạo repo GitHub thật; bước đó chờ
Duck duyệt riêng.

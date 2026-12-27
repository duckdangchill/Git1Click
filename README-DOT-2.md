# Git 1 Click — đợt 2: giao diện slate

Giao diện CustomTkinter slate xanh xám nối vào lõi đã test ở đợt 1.

## Chạy thử

```bash
pip install customtkinter
python3 app.py
```

Danh sách project lưu tại `~/.config/git-1-click/projects.json`.
Danh sách bỏ qua báo nhầm lưu tại `~/.config/git-1-click/allowlist.json`
(chỉ chứa dấu vân tay băm, không chứa giá trị key), nên tắt app không mất.

## Đã nối theo lưu ý review

- Mọi lần lưu/đẩy đều truyền `expected_fingerprint` của danh sách đang hiển
  thị; file mới xuất hiện sau lúc xem trước sẽ làm app dừng và bắt xem lại.
- Allowlist có đường dẫn lưu file cố định như trên.
- Chỉ một thao tác tại một thời điểm: bấm project khác lúc đang push sẽ
  hiện hộp báo rõ đang chạy thao tác nào cho project nào, không văng lỗi.
- Hộp xác nhận **Chưa quét hết nội dung** tách riêng khỏi hộp **File lớn**,
  mỗi hộp liệt kê đúng các file của nó.
- Push bị ngắt mà không kiểm tra lại được GitHub thì báo **chưa rõ đã lên
  GitHub hay chưa**, không kết luận chưa lên.
- File nhạy cảm đã được Git theo dõi kèm nhắc: nếu đã từng đẩy lên GitHub
  thì nó vẫn còn trong lịch sử GitHub và phải đổi/thu hồi key.
- Đóng app giữa thao tác sẽ hỏi tiếp tục chờ, hủy rồi đóng, hay ở lại.
- Nút **Thêm vào .gitignore** chỉ hiện khi ignore giải quyết được, có xem
  trước dòng sẽ thêm và xác nhận. Chỗ báo nhầm key bỏ qua được từng chỗ
  sau xác nhận.

Project chưa có Git và repo chưa có `origin` hiện nút của đợt 3 ở trạng
thái khóa, chưa tạo/gắn repo GitHub trong đợt này.

Ảnh chụp giao diện thật ở 5 trạng thái nằm trong thư mục `screenshots/`
của gói giao: sạch, có file sửa, bị chặn an toàn, repo dở dang, đã lưu
trên máy nhưng chưa đẩy lên. Chụp lại bằng:

```bash
xvfb-run -a -s "-screen 0 1180x760x24" python3 tools/make_screenshots.py screenshots
```

(cần thêm gói `mss` cho bước chụp).

Bản sửa đợt 2 theo review:

- Kết quả quét gắn với đúng project và đúng fingerprint; đổi thẻ lúc đang
  làm mới thì app quét lại project mới, không mượn kết quả của thẻ cũ.
- Khi một project đang chạy, nút ghi (Đẩy/Kéo và nút xử lý cảnh báo) khóa ở
  mọi project; kết quả busy không tắt thanh tiến triển hay nút Hủy của
  thao tác đang chạy thật.
- Thư mục project biến mất thì badge **Cần xử lý**.
- Danh sách file hiện tối đa 200 dòng, file bị chặn xếp đầu, phần còn lại
  ghi rõ "và N file khác" ngay ở dòng tóm tắt và cuối danh sách.
- Project đã quét thấy bị chặn thì badge **Cần xử lý** và nút Đẩy bị khóa.
- Nút chính và nút phụ có chiều rộng cố định, không bị cắt chữ; file
  conflict được đếm riêng trong dòng tóm tắt.
- Nội dung commit đã gõ được giữ riêng cho từng project cho tới khi commit
  thành công mới xóa.

Bản sửa tiếp theo:

- Thư mục được thêm không phải gốc repo (`rev-parse --show-toplevel` khác
  thư mục đó) thì badge **Cần xử lý**, khóa mọi nút ghi, ghi rõ gốc repo
  đang ở đâu và hướng dẫn thêm đúng thư mục gốc. App không tự `git init`
  lồng bên trong thư mục con.
- Khối **Bị chặn** và **Cảnh báo** cùng các nút xử lý nằm ở đầu khung xem
  trước, trước danh sách file.

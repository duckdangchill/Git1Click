# Git 1 Click

Lưu và đẩy code lên GitHub trong một click, không cần mở terminal gõ lệnh
Git. Mỗi project là một thẻ, nhìn badge là biết repo nào cần đẩy code.
App khóa cứng mọi thao tác nguy hiểm: không reset, không checkout, không
clean, không stash, không force push, không tự merge khi hai bên lệch.

## Cài đặt

Giao diện PySide6 (Qt), một bản chạy cả Windows lẫn Linux.

Linux: giải nén gói, mở terminal trong thư mục vừa giải nén rồi chạy:

```bash
./install.sh
```

Windows: giải nén gói rồi bấm đúp `install.bat` (cần Python và Git cài
sẵn). App mở bằng file `Git 1 Click.bat` trong
`%LOCALAPPDATA%\Git1Click`.

Script kiểm tra `python3` và `git` trước, tạo môi trường Python riêng
chứa PySide6, cài launcher và biểu tượng menu ứng dụng.
Không cần sudo, mọi thứ nằm trong thư mục nhà:

- App: `~/.local/share/git-1-click/`
- Launcher: `~/.local/bin/git-1-click`
- Biểu tượng menu: `~/.local/share/applications/git-1-click.desktop`

Thiếu GitHub CLI (`gh`) app vẫn dùng được để lưu/đẩy/kéo; riêng tạo repo
GitHub mới cần `gh` và đăng nhập một lần bằng `gh auth login`.

## Mở app và thêm project đầu tiên

Mở **Git 1 Click** từ menu ứng dụng, hoặc chạy `git-1-click` trong
terminal. Bấm **Thêm project**, chọn thư mục gốc của repo. Thẻ project
hiện branch và badge trạng thái; panel cạnh nút chính hiện số file thay
đổi, danh sách file và số commit chưa đẩy trước khi bấm.

- **Lưu & Đẩy lên GitHub**: quét an toàn, commit rồi push trong một click.
- **Kéo bản mới về**: chỉ fast-forward, file sửa không chồng lấn được giữ.
- Project chưa có Git: nút **Đưa project này lên GitHub** tạo repo
  Private mặc định sau khi xem trước `.gitignore`.
- Repo chưa có origin: **Gắn GitHub & Đẩy lên** tạo repo mới hoặc gắn
  repo đã có, giữ nguyên lịch sử.

File `.env`, database, key, `node_modules`, file từ 100 MB và key nằm
trong nội dung code bị chặn trước khi commit, kể cả khi đã nằm trong
commit chưa đẩy.

## Khi app không mở được

App ghi log tại `~/.local/share/git-1-click/git-1-click.log` và hiện hộp
thoại báo thiếu gì. Thiếu icon thì app vẫn mở bình thường.

## Gỡ cài đặt

```bash
./uninstall.sh
```

Danh sách project ở `~/.config/git-1-click` được giữ lại. Muốn xóa cả
danh sách: `./uninstall.sh --purge`.

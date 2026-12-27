# Git 1 Click (Tauri v2)

Lõi Rust + giao diện HTML/CSS/JS thuần chạy trên WebView của hệ điều hành
(WebKitGTK trên Linux, WebView2 trên Windows). Không còn egui/eframe.

## Cài Linux
Giải nén, chạy `./install.sh` một lần. Sau đó mở từ menu ứng dụng.
Máy cần Git; tính năng đăng nhập/tạo repo GitHub cần GitHub CLI (`gh`).

## Windows
Tải gói từ GitHub Actions (artifact git-1-click-windows) hoặc installer
NSIS/MSI khi phát hành. WebView2 có sẵn trên Windows 10/11.

## An toàn
Không reset/checkout/clean/stash/force-push. Quét .env/database/key/
node_modules/file lớn/key trong nội dung kể cả commit chưa đẩy.
Repo tạo mới mặc định Private và xác minh PRIVATE trước khi đẩy.

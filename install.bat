@echo off
rem Git 1 Click installer for Windows. No admin rights needed.
setlocal
cd /d "%~dp0"
where winget >nul 2>nul && (
  where python >nul 2>nul || winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
  where git >nul 2>nul || winget install -e --id Git.Git --accept-source-agreements --accept-package-agreements
  where gh >nul 2>nul || winget install -e --id GitHub.cli --accept-source-agreements --accept-package-agreements
)
rem Reload PATH from registry so winget-installed tools are found now.
for /f "tokens=2*" %%a in ('reg query "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Environment" /v Path 2^>nul') do set "SYS_PATH=%%b"
for /f "tokens=2*" %%a in ('reg query "HKCU\Environment" /v Path 2^>nul') do set "USR_PATH=%%b"
if defined SYS_PATH set "PATH=%SYS_PATH%;%USR_PATH%;%PATH%"
where python >nul 2>nul || (echo Chua tim thay Python. Neu vua cai bang winget, hay mo lai trinh cai nay. Hoac cai Python tu python.org roi chay lai. & pause & exit /b 1)
where git >nul 2>nul || (echo Chua tim thay Git. Neu vua cai bang winget, hay mo lai trinh cai nay. Hoac cai Git tu git-scm.com roi chay lai. & pause & exit /b 1)
where gh >nul 2>nul || echo Luu y: chua co GitHub CLI, nut dang nhap/tao repo se can cai gh.
python -m venv "%LOCALAPPDATA%\Git1Click\venv" || (echo Khong tao duoc moi truong Python. & pause & exit /b 1)
"%LOCALAPPDATA%\Git1Click\venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
"%LOCALAPPDATA%\Git1Click\venv\Scripts\python.exe" -m pip install --quiet "PySide6>=6.6,<7" || (echo Khong cai duoc PySide6, kiem tra mang roi chay lai. & pause & exit /b 1)
mkdir "%LOCALAPPDATA%\Git1Click\app" 2>nul
copy /y qt_app.py app_config.py git_core.py github_ops.py gui_logic.py safety.py run.py "%LOCALAPPDATA%\Git1Click\app\" >nul
> "%LOCALAPPDATA%\Git1Click\Git 1 Click.bat" echo @echo off
>> "%LOCALAPPDATA%\Git1Click\Git 1 Click.bat" echo start "" "%LOCALAPPDATA%\Git1Click\venv\Scripts\pythonw.exe" "%LOCALAPPDATA%\Git1Click\app\run.py"
echo Da cai Git 1 Click. Mo bang file "Git 1 Click.bat" trong %LOCALAPPDATA%\Git1Click
pause

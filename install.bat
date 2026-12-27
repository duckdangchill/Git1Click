@echo off
rem Git 1 Click installer for Windows. No admin rights needed.
setlocal
cd /d "%~dp0"
where python >nul 2>nul || (echo May chua co Python. Cai Python tu python.org roi chay lai. & pause & exit /b 1)
where git >nul 2>nul || (echo May chua co Git. Cai Git tu git-scm.com roi chay lai. & pause & exit /b 1)
python -m venv "%LOCALAPPDATA%\Git1Click\venv" || (echo Khong tao duoc moi truong Python. & pause & exit /b 1)
"%LOCALAPPDATA%\Git1Click\venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
"%LOCALAPPDATA%\Git1Click\venv\Scripts\python.exe" -m pip install --quiet "PySide6>=6.6,<7" || (echo Khong cai duoc PySide6, kiem tra mang roi chay lai. & pause & exit /b 1)
mkdir "%LOCALAPPDATA%\Git1Click\app" 2>nul
copy /y qt_app.py app_config.py git_core.py github_ops.py gui_logic.py safety.py run.py "%LOCALAPPDATA%\Git1Click\app\" >nul
> "%LOCALAPPDATA%\Git1Click\Git 1 Click.bat" echo @echo off
>> "%LOCALAPPDATA%\Git1Click\Git 1 Click.bat" echo start "" "%LOCALAPPDATA%\Git1Click\venv\Scripts\pythonw.exe" "%LOCALAPPDATA%\Git1Click\app\run.py"
echo Da cai Git 1 Click. Mo bang file "Git 1 Click.bat" trong %LOCALAPPDATA%\Git1Click
pause

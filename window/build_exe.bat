@echo off
setlocal
cd /d "%~dp0.."
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "agent客户端" ^
  --distpath ..\dist --workpath ..\build --specpath ..\build ^
  --paths . --collect-all pyautogui --hidden-import pyperclip ^
  --hidden-import pygetwindow --hidden-import PIL._tkinter_finder ^
  window_entry.py
if errorlevel 1 pause

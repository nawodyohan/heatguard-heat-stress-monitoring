@echo off
REM HEATGUARD server - double-click to start. Close this window to stop.
cd /d "%~dp0"
echo.
echo Your PC IP address on the hotspot (put this in the watch code SERVER_URL):
ipconfig | findstr /C:"IPv4" | findstr "192.168.43."
echo.
echo Dashboard : http://127.0.0.1:5000/
echo Station   : http://127.0.0.1:5000/station
echo.
".venv\Scripts\python.exe" -u server.py
pause

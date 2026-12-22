@echo off
chcp 65001 >nul
cd /d %~dp0
echo 正在跑一輪模擬掃描，請稍等...
py engine.py || python engine.py
echo.
echo 正在開啟網頁 http://localhost:8000
echo 看完後回到這個視窗按 Ctrl+C 停止
start http://localhost:8000
py server.py || python server.py
pause

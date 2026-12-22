#!/bin/bash
cd "$(dirname "$0")"
echo "正在跑一輪模擬掃描，請稍等..."
python3 engine.py
echo "正在開啟網頁 http://localhost:8000"
echo "看完後回到這個視窗按 Ctrl+C 停止"
open http://localhost:8000
python3 server.py

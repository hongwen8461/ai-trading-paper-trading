#!/usr/bin/env python3
"""本機伺服器：顯示儀表板 + 讓網頁上的選幣設定能存回 data/settings.json。

GitHub Pages 是靜態網站，網頁沒辦法把設定寫回 repo；
在本機用這個伺服器開啟時，選幣功能可以直接儲存並立即跑一輪。
用法：python3 server.py  → 瀏覽器開 http://localhost:8000
"""
from __future__ import annotations

import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import engine

ROOT = Path(__file__).resolve().parent
_run_lock = threading.Lock()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/api/settings":
            self._json(engine.load_settings())
        else:
            super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json({"ok": False, "error": "bad json"}, 400)
            return
        if path == "/api/settings":
            settings = engine.normalize_settings(payload)
            engine.SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            engine.SETTINGS_PATH.write_text(
                json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
            self._json({"ok": True, "settings": settings})
        elif path == "/api/run":
            if not _run_lock.acquire(blocking=False):
                self._json({"ok": False, "error": "already running"}, 409)
                return
            try:
                summary = engine.run_cycle()
                self._json({"ok": True, "accounts": summary})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
            finally:
                _run_lock.release()
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print("儀表板：http://localhost:8000 （Ctrl+C 停止）")
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()

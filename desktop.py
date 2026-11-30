"""豆绿桌面版启动器：本地 FastAPI + PyWebView。

不是打开云端网址的空壳：应用会启动本机 FastAPI，SQLite 和照片都保存在
用户本机的应用数据目录，WebView 只加载 127.0.0.1 上的本地服务。
"""

from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path


APP_NAME = "Doulv"
WINDOW_TITLE = "豆绿 · 减脂搭子"


def desktop_data_dir() -> Path:
    override = os.environ.get("DOULV_DESKTOP_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home()))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return (base / APP_NAME / "data").resolve()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalBackend:
    def __init__(self) -> None:
        import uvicorn
        import app as backend

        self.port = free_port()
        config = uvicorn.Config(
            backend.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            loop="asyncio",
            http="h11",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.server.run,
            name="doulv-backend",
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def start(self) -> None:
        self.thread.start()

    def wait_ready(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        health = f"http://127.0.0.1:{self.port}/api/health"
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(health, timeout=0.8) as response:
                    if response.status == 200:
                        return True
            except Exception:
                time.sleep(0.15)
        return False

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


def show_error(message: str) -> None:
    logging.exception(message)
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, WINDOW_TITLE, 0x10)
            return
        except Exception:
            pass
    print(message, file=sys.stderr)


def main() -> None:
    data_dir = desktop_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DOULV_DATA_DIR"] = str(data_dir)
    log_path = data_dir / "doulv-desktop.log"
    logging.basicConfig(
        filename=str(log_path),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        import webview
    except Exception as exc:
        show_error(
            "桌面组件没有安装完整。\n\n"
            "请先运行：pip install -r requirements-desktop.txt\n"
            f"\n错误：{exc}"
        )
        return

    backend = LocalBackend()
    backend.start()
    if not backend.wait_ready():
        backend.stop()
        show_error(
            "本地服务启动失败，请查看日志：\n"
            f"{log_path}\n\n"
            "常见原因：端口被占用、Python 依赖缺失。"
        )
        return

    logging.info("backend ready at %s, data=%s", backend.url, data_dir)
    try:
        webview.create_window(
            WINDOW_TITLE,
            backend.url,
            width=430,
            height=860,
            min_size=(360, 620),
            background_color="#f5f1e8",
            text_select=True,
        )
        webview.start(debug=False, gui="edgechromium" if os.name == "nt" else None)
    finally:
        backend.stop()
        logging.info("backend stopped")


if __name__ == "__main__":
    main()

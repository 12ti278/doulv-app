"""下载 Vosk 中文小模型到 models/（源码运行时使用）。

桌面安装包已经内置模型，普通用户不需要运行本脚本。
"""
from pathlib import Path
import shutil
import urllib.request
import zipfile

URL = "https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip"
ROOT = Path(__file__).resolve().parent.parent
MODEL_DIR = ROOT / "models" / "vosk-model-small-cn-0.22"
ZIP_PATH = ROOT / "models" / "vosk-model-small-cn-0.22.zip"

if MODEL_DIR.exists():
    print("模型已存在：", MODEL_DIR)
else:
    ZIP_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not ZIP_PATH.exists():
        print("下载模型：", URL)
        with urllib.request.urlopen(URL, timeout=180) as resp, open(ZIP_PATH, "wb") as out:
            shutil.copyfileobj(resp, out)
    print("解压模型…")
    with zipfile.ZipFile(ZIP_PATH) as zf:
        zf.extractall(ZIP_PATH.parent)
    print("完成：", MODEL_DIR)

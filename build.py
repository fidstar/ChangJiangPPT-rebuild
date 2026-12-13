# -*- coding: utf-8 -*-
"""用 PyInstaller 打包 Windows exe 或 macOS app。"""
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
APP_NAME = "长江雨课堂PPT批量下载器"


def make_icon(path: Path):
    S = 512
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.28), fill=(63, 115, 152, 255))

    tri = [(int(S * 0.375), int(S * 0.295)),
           (int(S * 0.375), int(S * 0.705)),
           (int(S * 0.715), int(S * 0.5))]
    d.polygon(tri, fill=(255, 255, 255, 245))
    r = int(S * 0.028)
    for x, y in tri:
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 245))

    if path.suffix == ".icns":
        img.save(path, format="ICNS")
    else:
        img.save(path, format="ICO",
                 sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])


def main():
    is_mac = sys.platform == "darwin"
    cache = ROOT / "_dev" / "pyi_cache"
    cache.mkdir(parents=True, exist_ok=True)
    icon = cache / ("icon.icns" if is_mac else "icon.ico")
    make_icon(icon)

    # 打包缓存与临时文件全部落在工作区内，不占用 C 盘
    os.environ["PYINSTALLER_CONFIG_DIR"] = str(cache)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir" if is_mac else "--onefile", "--windowed",
        "--name", APP_NAME,
        "--icon", str(icon),
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
    ]
    if is_mac:
        cmd += ["--osx-bundle-identifier", "com.changjiangppt.downloader"]
    for m in [
        "tkinter", "playwright",
        "PyQt5.QtWebEngineWidgets", "PyQt5.QtWebEngineCore", "PyQt5.QtQml",
        "PyQt5.QtQuick", "PyQt5.QtQuickWidgets", "PyQt5.QtMultimedia",
        "PyQt5.QtMultimediaWidgets", "PyQt5.QtBluetooth", "PyQt5.QtNfc",
        "PyQt5.QtPositioning", "PyQt5.QtLocation", "PyQt5.QtSerialPort",
        "PyQt5.QtSql", "PyQt5.QtTest", "PyQt5.QtDesigner", "PyQt5.QtHelp",
        "PyQt5.QtXmlPatterns",
        "numpy", "cryptography", "psutil", "bcrypt", "mitmproxy",
        "OpenSSL", "cffi", "urllib3.contrib.pyopenssl",
    ]:
        cmd += ["--exclude-module", m]
    for h in ["PyQt5.QtSvg"]:
        cmd += ["--hidden-import", h]
    cmd.append(str(ROOT / "app.py"))
    subprocess.run(cmd, cwd=str(ROOT), check=True)


if __name__ == "__main__":
    main()

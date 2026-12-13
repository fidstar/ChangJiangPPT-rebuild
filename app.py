# -*- coding: utf-8 -*-
"""
长江雨课堂 PPT 批量下载器 · 单文件重构版

- 下载引擎（课程扫描 / 并发下载 / 指纹去重 / 断点续传）与原项目保持一致
- 界面基于 PyQt5 自制：扁平化、SVG 自绘图标、日间/夜间主题、动效按钮
- 使用 PyInstaller 打包为单文件 exe，打开即用
"""
import sys
import os
import io
import json
import time
import socket
import ctypes
import hashlib
import shutil
import threading
import subprocess
import unicodedata
from pathlib import Path, PureWindowsPath
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import websocket
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from PyQt5.QtCore import (
    Qt, QSize, QRectF, QPointF, QTimer, QPropertyAnimation, QVariantAnimation,
    QEasingCurve, pyqtSignal, QByteArray,
)
from PyQt5.QtGui import (
    QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen,
    QPixmap, QTextOption, QLinearGradient, QBrush,
)
from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QVBoxLayout, QHBoxLayout,
    QGraphicsDropShadowEffect, QScrollArea, QPlainTextEdit, QLineEdit,
    QDialog, QSizePolicy, QFileDialog, QMessageBox, QGraphicsOpacityEffect,
    QStackedWidget,
)
from PyQt5.QtSvg import QSvgRenderer


# ============================ 路径与配置 ============================

def _app_dir():
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        app_dir = Path.home() / "Library" / "Application Support" / "ChangJiangPPT"
        app_dir.mkdir(parents=True, exist_ok=True)
        return app_dir
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = _app_dir()
DEFAULT_OUTPUT_DIR = Path.home() / "Downloads" if sys.platform == "darwin" else APP_DIR / "output"


def _data_dir():
    """数据（配置/日志）一律存放在程序所在目录，不占用 C 盘或其他位置"""
    return APP_DIR


DATA_DIR = _data_dir()
CONFIG_FILE = DATA_DIR / "config.json"
SETTINGS_FILE = DATA_DIR / "settings.json"


def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data):
    try:
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ============================ 一键登录（CDP 自动取 Cookie） ============================

LOGIN_URL = "https://changjiang.yuketang.cn/v2/web/studentLog"


class _LoginCancelled(Exception):
    pass


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _find_browser():
    """查找本机 Chrome / Edge"""
    if sys.platform == "darwin":
        for name in ("Google Chrome", "Microsoft Edge"):
            for base in (Path("/Applications"), Path.home() / "Applications"):
                executable = base / f"{name}.app" / "Contents" / "MacOS" / name
                if executable.is_file():
                    return str(executable)
    for exe in ("Google/Chrome/Application/chrome.exe",
                "Microsoft/Edge/Application/msedge.exe"):
        for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(var)
            if not base:
                continue
            p = Path(base) / exe
            if p.exists():
                return str(p)
    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe"):
        p = shutil.which(name)
        if p:
            return p
    return ""


def _is_yuketang_domain(domain):
    dom = domain.lstrip(".").lower()
    return dom == "yuketang.cn" or dom.endswith(".yuketang.cn")


def _yuketang_cookie_string(cookies):
    """从浏览器 Cookie 中筛选雨课堂 Cookie，返回 (cookie串, 学校ID, 是否含 sessionid)"""
    now = time.time()
    best = {}
    for c in cookies or []:
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        domain = str(c.get("domain") or "")
        if not name or not value or not _is_yuketang_domain(domain):
            continue
        try:
            exp = float(c.get("expires", -1))
        except Exception:
            exp = -1
        if exp > 0 and exp < now:
            continue
        path = str(c.get("path") or "/")
        score = (1 if "changjiang" in domain else 0,
                 len(path),
                 exp if exp > 0 else 10 ** 12)
        if name not in best or score > best[name][0]:
            best[name] = (score, value)

    if "sessionid" not in best:
        return "", "", False

    uid = ""
    for key in ("university_id", "uv_id"):
        if key in best and str(best[key][1]).isdigit():
            uid = str(best[key][1])
            break
    parts = sorted(f"{k}={v}" for k, (_s, v) in best.items())
    return "; ".join(parts), uid, True


class _CDP:
    """极简 Chrome DevTools Protocol 客户端"""

    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=6)
        self._id = 0

    def call(self, method, params=None, timeout=6):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result", {})
        raise TimeoutError(method)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ============================ 下载引擎（沿用原逻辑） ============================

URLS = [("changjiang", "https://changjiang.yuketang.cn"), ("www", "https://www.yuketang.cn")]
_base = None


class Engine:
    """核心引擎：负责 API 请求、课件解析、图片下载与 PDF 合成"""

    def __init__(self):
        self.cookies = {}
        self.uid = ""
        self.base = ""
        self.s = None
        self.stop = False
        self.pause = False
        self._ck = {}
        self.auth_ok = None

    def load(self):
        """从 config.json 加载已保存的 Cookie 和学校 ID"""
        if not CONFIG_FILE.exists():
            return False
        try:
            d = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            r = str(d.get("cookie", "")).strip()
            if not r:
                return False
            self.cookies = self._p(r)
            u = str(d.get("uid", ""))
            self.uid = u if u else self._du()
            return True
        except Exception:
            return False

    def save(self, raw, uid=""):
        """保存 Cookie 和学校 ID 到 config.json"""
        data = {"cookie": raw, "uid": uid if uid else self._du()}
        CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.cookies = self._p(raw)
        self.uid = data["uid"]

    def _p(self, s):
        """解析 Cookie 字符串为字典"""
        d = {}
        for x in s.split(";"):
            x = x.strip()
            if "=" in x:
                k, v = x.split("=", 1)
                d[k.strip()] = v.strip()
        return d

    def _du(self):
        """从 Cookie 中提取学校 ID"""
        for k in ("university_id", "uv_id"):
            v = self.cookies.get(k, "")
            if v.isdigit():
                return v
        return ""

    def mk(self, cid=""):
        """创建带 Cookie 和请求头的 requests.Session"""
        cs = self.cookies.get("csrftoken", "")
        s = requests.Session()
        s.cookies.update(self.cookies)
        adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20,
                              max_retries=Retry(total=2, backoff_factor=0.1))
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        h = {"Accept": "application/json", "User-Agent": "Mozilla/5.0", "X-CSRFToken": cs,
             "X-Client": "web", "Xt-Agent": "web", "classroom-id": cid, "xtbz": "ykt"}
        if self.uid:
            h["university-id"] = h["uv-id"] = self.uid
        s.headers.update(h)
        return s

    def detect(self):
        """探测可用的雨课堂 API 域名，并校验 Cookie 是否有效"""
        global _base
        s = self.mk()
        got_response = False
        for _, url in URLS:
            try:
                r = s.get(f"{url}/v2/api/web/userinfo", timeout=8)
                j = r.json()
                got_response = True
                if j.get("errcode") == 0:
                    _base = url
                    self.base = url
                    self.auth_ok = True
                    return url
            except Exception:
                pass
        self.auth_ok = False if got_response else None
        _base = _base or URLS[0][1]
        self.base = _base
        return _base

    def api(self, url, prm=None):
        try:
            return self.s.get(url, params=prm, timeout=15).json()
        except Exception:
            return {}

    def courses(self):
        """获取当前账号的全部课程列表"""
        d = self.api(f"{self.base}/v2/api/web/courses/list", {"identity": 2})
        if not d or d.get("errcode") != 0:
            return []
        r = d.get("data", {})
        return r if isinstance(r, list) else r.get("list", [])

    def lessons(self, cid):
        """分页获取指定课程的课时列表"""
        xs = []
        p = 0
        while True:
            d = self.api(f"{self.base}/v2/api/web/logs/learn/{cid}",
                         {"actype": 14, "page": p, "offset": 20, "sort": -1})
            if not d or d.get("errcode") != 0:
                break
            xs.extend(d["data"].get("activities", []))
            if not d["data"].get("has_more"):
                break
            p += 1
            time.sleep(0.3)
        return xs

    def pres(self, lid):
        """获取指定课时的课件列表"""
        d = self.api(f"{self.base}/api/v3/lesson-summary/student", {"lesson_id": lid})
        if not d or d.get("code") != 0:
            return []
        return d.get("data", {}).get("presentations", [])

    def slides(self, lid, pid):
        """获取课件中每一页幻灯片的封面图 URL 列表"""
        d = self.api(f"{self.base}/api/v3/lesson-summary/student/presentation",
                     {"presentation_id": pid, "lesson_id": lid})
        if not d or d.get("code") != 0:
            return []
        return [s["cover"] for s in d.get("data", {}).get("slides", []) if s.get("cover")]

    def dlimg(self, url):
        """单张图片下载，最多重试 3 次"""
        for _ in range(3):
            try:
                r = requests.get(
                    url,
                    headers=self.s.headers if self.s else {"User-Agent": "Mozilla/5.0"},
                    cookies=self.cookies,
                    timeout=10,
                )
                if r.status_code == 200:
                    return r.content
                time.sleep(0.3)
            except Exception:
                time.sleep(0.3)
        return None

    def dl_slides(self, urls, prog_cb=None, workers=8):
        """并发下载多张幻灯片图片，保持原始顺序"""
        results = [None] * len(urls)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(self.dlimg, u): i for i, u in enumerate(urls)}
            completed = 0
            for f in as_completed(futures):
                i = futures[f]
                completed += 1
                try:
                    results[i] = f.result()
                except Exception:
                    pass
                if prog_cb and completed % 3 == 0:
                    prog_cb(completed, len(urls))
        return results

    def pdf(self, imgs, path):
        """将多张图片字节流合成为单个 PDF 文件"""
        ps = []
        for b in imgs:
            if not b:
                continue
            try:
                ps.append(Image.open(io.BytesIO(b)).convert("RGB"))
            except Exception:
                pass
        if not ps:
            return False
        ps[0].save(path, save_all=True, append_images=ps[1:], format="PDF")
        return True

    @staticmethod
    def saf(s):
        """过滤文件名中的非法字符"""
        return "".join(c if c not in r'\/:*?"<>|' else "_" for c in s).strip()

    def run(self, cid, d, prog, log):
        """主下载流程：扫描课件 → 并发下载幻灯片 → 合成 PDF"""
        self.s = self.mk(cid)
        d.mkdir(parents=True, exist_ok=True)
        cf = d / ".dl.json"
        hf_ = d / ".hash.json"
        ck = d / ".ckpt.json"

        cache = {}
        if cf.exists():
            try:
                cache = json.loads(cf.read_text(encoding="utf-8"))
            except Exception:
                pass

        start = 0
        if cid in self._ck:
            start = self._ck[cid]
        elif ck.exists():
            try:
                start = json.loads(ck.read_text(encoding="utf-8")).get("i", 0)
            except Exception:
                pass

        ls = self.lessons(cid)
        if not ls:
            log("[无课时]")
            return

        log("扫描课件...")
        pres = []
        for li, l in enumerate(ls):
            lid = l.get("courseware_id", "")
            lt = l.get("title", "?")
            for p in self.pres(lid):
                pid = p.get("id", "")
                pt = p.get("title", "")
                if not pid:
                    continue
                sls = self.slides(lid, pid)
                fp = hashlib.md5("|".join(sls).encode()).hexdigest() if sls else None
                nm = self.saf(pt if pt else lt) + ".pdf"
                pres.append({"lid": lid, "pid": pid, "sls": sls, "fp": fp, "nm": nm})
            prog(li + 1, len(ls), f"扫描 {li + 1}/{len(ls)}")

        total = len(pres)
        s = {"n": 0, "d": 0, "s": 0, "f": 0}

        hc = {}
        for pid_, fp_ in self._ldh(hf_).items():
            if fp_ and pid_ in cache:
                hc[fp_] = (pid_, cache[pid_])

        if start > 0:
            log(f"[从第{start + 1}/{total}个继续]")
        for i in range(start, total):
            while self.pause and not self.stop:
                time.sleep(0.3)
            if self.stop:
                self._ck[cid] = i
                self._svc(ck, i)
                return
            it = pres[i]
            pid = it["pid"]
            nm = it["nm"]
            fp = it["fp"]
            sls = it["sls"]
            out = str(d / nm)

            if pid in cache:
                ex = cache[pid]
                if os.path.exists(ex) and os.path.abspath(ex) != os.path.abspath(out):
                    shutil.copy2(ex, out)
                s["d"] += 1
                prog(i + 1, total)
                self._svc(ck, i + 1)
                continue

            if os.path.exists(out):
                cache[pid] = out
                if fp:
                    self._svh(hf_, pid, fp)
                    hc[fp] = (pid, out)
                self._sv(cf, cache)
                s["s"] += 1
                prog(i + 1, total)
                self._svc(ck, i + 1)
                continue

            if fp and fp in hc:
                ep, ex = hc[fp]
                if os.path.exists(ex):
                    shutil.copy2(ex, out)
                    cache[pid] = ex
                    self._sv(cf, cache)
                s["d"] += 1
                log(f"[重复] {nm}")
                prog(i + 1, total)
                self._svc(ck, i + 1)
                continue

            log(f"[下载] {len(sls)}页 -> {nm}")
            if not sls:
                s["f"] += 1
                prog(i + 1, total)
                self._svc(ck, i + 1)
                continue
            if self.stop:
                self._ck[cid] = i
                self._svc(ck, i)
                return
            while self.pause and not self.stop:
                time.sleep(0.3)

            def _pg(cur, tot, _nm=nm, _i=i):
                prog(_i + 1, total, f"{_nm[:30]} {cur}/{tot}")

            raw_im = self.dl_slides(sls, prog_cb=_pg)
            im = [b for b in raw_im if b]
            if len(im) < len(sls) * 0.8:
                log(f"[失败] {nm} (仅下载{len(im)}/{len(sls)}页,成功率不足80%)")
                s["f"] += 1
                prog(i + 1, total)
                self._svc(ck, i + 1)
                continue

            if self.pdf(im, out):
                cache[pid] = out
                if fp:
                    self._svh(hf_, pid, fp)
                    hc[fp] = (pid, out)
                self._sv(cf, cache)
                s["n"] += 1
                log(f"[完成] {nm} ({len(im)}页)")
            else:
                s["f"] += 1
            prog(i + 1, total)
            self._svc(ck, i + 1)
            time.sleep(0.15)

        if ck.exists():
            ck.unlink()
        self._ck.pop(cid, None)
        log(f"共{total} | 新:{s['n']} 重复:{s['d']} 跳过:{s['s']} 失败:{s['f']}")

    def _sv(self, p, d):
        try:
            p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _svh(self, p, pid, fp):
        try:
            d = {}
            if p.exists():
                d = json.loads(p.read_text(encoding="utf-8"))
            d[pid] = fp
            p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _ldh(self, p):
        try:
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _svc(self, p, i):
        try:
            p.write_text(json.dumps({"i": i}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


# ============================ 主题与图标 ============================

class Theme:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


LIGHT = Theme(
    surface="#F5F5F7",
    sidebar="#F5F5F7",
    card="#FFFFFF",
    card_border="#E5E5EA",
    separator="#D8D8DC",
    window_border="#E5E5EA",
    text="#000000",
    text2="#6C6C70",
    text3="#8E8E93",
    accent="#3F7398",
    accent_hover="#356486",
    accent_soft="#E9F0F5",
    on_accent="#FFFFFF",
    primary_bg="#3F7398",
    primary_hover="#356486",
    primary_fg="#FFFFFF",
    secondary_bg="#E8E8ED",
    secondary_hover="#DEDEE3",
    secondary_fg="#000000",
    hover_fill="#ECECF0",
    field="#EFEFF2",
    disabled_bg="#E9E9ED",
    disabled_fg="#AEAEB2",
    disabled_border="#E9E9ED",
    success="#3C8A5F",
    warn="#A9772F",
    danger="#B5534D",
    danger_soft="#F6E9E7",
    close_hover="#C42B1C",
    success_soft="#E8F2EB",
    log_bg="#FFFFFF",
    log_text="#3C3C43",
    scroll="#C7C7CC",
    scroll_hover="#AEAEB2",
    row_hover="#F2F2F7",
    track="#E5E5EA",
    switch_track="#E9E9EB",
    switch_indicator="#FFFFFF",
    switch_indicator_border="#E3E3E8",
    switch_selected_fg="#000000",
    switch_unselected_fg="#6C6C70",
    check_border="#C7C7CC",
    tooltip_bg="#1C1C1E",
    tooltip_text="#FFFFFF",
    shadow=(0, 0, 0, 40),
)

DARK = Theme(
    surface="#000000",
    sidebar="#000000",
    card="#1C1C1E",
    card_border="#2C2C2E",
    separator="#38383A",
    window_border="#2C2C2E",
    text="#FFFFFF",
    text2="#98989D",
    text3="#636366",
    accent="#6E9DBC",
    accent_hover="#86B1CB",
    accent_soft="#1A2A34",
    on_accent="#FFFFFF",
    primary_bg="#4A7EA1",
    primary_hover="#5A8FB3",
    primary_fg="#FFFFFF",
    secondary_bg="#2C2C2E",
    secondary_hover="#3A3A3C",
    secondary_fg="#FFFFFF",
    hover_fill="#2C2C2E",
    field="#2C2C2E",
    disabled_bg="#2C2C2E",
    disabled_fg="#636366",
    disabled_border="#2C2C2E",
    success="#5FAF80",
    warn="#D2A24A",
    danger="#D4766E",
    danger_soft="#33201E",
    close_hover="#C42B1C",
    success_soft="#16281C",
    log_bg="#1C1C1E",
    log_text="#C7C7CC",
    scroll="#48484A",
    scroll_hover="#636366",
    row_hover="#2C2C2E",
    track="#38383A",
    switch_track="#2C2C2E",
    switch_indicator="#636366",
    switch_indicator_border="#636366",
    switch_selected_fg="#FFFFFF",
    switch_unselected_fg="#98989D",
    check_border="#48484A",
    tooltip_bg="#F2F2F2",
    tooltip_text="#000000",
    shadow=(0, 0, 0, 170),
)

ICONS = {
    "sun": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4.1"/><path d="M12 2.8v2.1M12 19.1v2.1M2.8 12h2.1M19.1 12h2.1M5.1 5.1l1.5 1.5M17.4 17.4l1.5 1.5M18.9 5.1l-1.5 1.5M6.6 17.4l-1.5 1.5"/></svg>',
    "moon": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20.2 14.3A8.3 8.3 0 0 1 9.7 3.8 8.4 8.4 0 1 0 20.2 14.3Z"/></svg>',
    "refresh": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12.5a8 8 0 1 1-2.4-5.7"/><path d="M20 4.2v4.4h-4.4"/></svg>',
    "select": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3.4" y="3.4" width="17.2" height="17.2" rx="4.4"/><path d="M8.1 12.2l2.7 2.7 5.4-5.6"/></svg>',
    "clear": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3.4" y="3.4" width="17.2" height="17.2" rx="4.4"/><path d="M9.3 9.3l5.4 5.4M14.7 9.3l-5.4 5.4"/></svg>',
    "folder": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3.4 7.6A2.6 2.6 0 0 1 6 5h3.2l2.1 2.3H18a2.6 2.6 0 0 1 2.6 2.6v6.6A2.6 2.6 0 0 1 18 19.1H6a2.6 2.6 0 0 1-2.6-2.6Z"/></svg>',
    "download": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3.8v9.6"/><path d="M8.2 10l3.8 3.8 3.8-3.8"/><path d="M4.8 19.2h14.4"/></svg>',
    "pause": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="2.4" stroke-linecap="round"><path d="M9.2 5.4v13.2M14.8 5.4v13.2"/></svg>',
    "play": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"><path d="M8.6 5.5a.9.9 0 0 1 1.35-.75l8.3 6.5a.9.9 0 0 1 0 1.5l-8.3 6.5A.9.9 0 0 1 8.6 18.5Z" fill="__C__"/></svg>',
    "stop": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"><rect x="6.6" y="6.6" width="10.8" height="10.8" rx="2.6" fill="__C__"/></svg>',
    "globe": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8.4"/><path d="M3.6 12h16.8"/><path d="M12 3.6c2.2 2.3 3.3 5.2 3.3 8.4S14.2 18.1 12 20.4C9.8 18.1 8.7 15.2 8.7 12S9.8 5.9 12 3.6Z"/></svg>',
    "clipboard": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="4.6" width="12" height="15.8" rx="2.6"/><path d="M9.6 4.6v-.8a1.4 1.4 0 0 1 1.4-1.4h2a1.4 1.4 0 0 1 1.4 1.4v.8"/><path d="M9.2 10.2h5.6M9.2 13.8h5.6"/></svg>',
    "min": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round"><path d="M6.4 12h11.2"/></svg>',
    "close": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round"><path d="M7 7l10 10M17 7L7 17"/></svg>',
    "back": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 6l-6 6 6 6"/><path d="M8.8 12h10"/></svg>',
    "check": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="__C__" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5.2 12.4l4.3 4.3 9.3-9.6"/></svg>',
}

_icon_cache = {}


def icon_pixmap(name, color, size=16):
    key = (name, color, size)
    if key in _icon_cache:
        return _icon_cache[key]
    svg = ICONS.get(name, "")
    renderer = None
    if svg:
        renderer = QSvgRenderer(QByteArray(svg.replace("__C__", color).encode("utf-8")))
    dpr = 2
    pm = QPixmap(int(size * dpr), int(size * dpr))
    pm.fill(Qt.transparent)
    if renderer is not None and renderer.isValid():
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        renderer.render(p, QRectF(0, 0, size * dpr, size * dpr))
        p.end()
    pm.setDevicePixelRatio(dpr)
    _icon_cache[key] = pm
    return pm


def ui_font(px=13, weight=QFont.Normal):
    f = QFont()
    try:
        f.setFamilies(["SF Pro Text", "SF Pro Display", "Helvetica Neue",
                       "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei"])
    except AttributeError:
        f.setFamily("Microsoft YaHei UI")
    f.setPixelSize(px)
    f.setWeight(weight)
    f.setStyleStrategy(QFont.PreferAntialias)
    return f


def mixc(a, b, t):
    a = QColor(a)
    b = QColor(b)
    t = max(0.0, min(1.0, float(t)))
    return QColor(
        int(a.red() + (b.red() - a.red()) * t),
        int(a.green() + (b.green() - a.green()) * t),
        int(a.blue() + (b.blue() - a.blue()) * t),
        int(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


def draw_logo(p, rect, c1, c2=None):
    path = QPainterPath()
    r = rect.width() * 0.22
    path.addRoundedRect(rect, r, r)
    p.fillPath(path, QColor(c1))
    w = rect.width()
    cx = rect.center().x() + w * 0.03
    cy = rect.center().y()
    tri = QPainterPath()
    tri.moveTo(cx - w * 0.145, cy - w * 0.185)
    tri.lineTo(cx + w * 0.205, cy)
    tri.lineTo(cx - w * 0.145, cy + w * 0.185)
    tri.closeSubpath()
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 245))
    p.drawPath(tri)


class LogoMark(QWidget):
    def __init__(self, size=28, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self.setFixedSize(size, size)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        draw_logo(p, QRectF(0, 0, self.width(), self.height()), self.t.accent)


# ============================ 基础控件 ============================

class Surface(QWidget):
    """窗口主面板：Apple 风格圆角与细边框"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.t = LIGHT

    def apply_theme(self, t):
        self.t = t
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(self.t.window_border), 1))
        p.setBrush(QColor(self.t.surface))
        p.drawRoundedRect(r, 12, 12)


class Card(QWidget):
    """分组卡片：12px 圆角、细边框"""

    def __init__(self, parent=None, radius=12):
        super().__init__(parent)
        self.t = LIGHT
        self.radius = radius

    def apply_theme(self, t):
        self.t = t
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(self.t.card_border), 1))
        p.setBrush(QColor(self.t.card))
        p.drawRoundedRect(r, self.radius, self.radius)


class Sidebar(QWidget):
    """左侧栏：Apple 侧边栏材质与右侧分隔线"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.t = LIGHT

    def apply_theme(self, t):
        self.t = t
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setPen(QPen(QColor(self.t.separator), 1))
        x = self.width() - 0.5
        p.drawLine(QPointF(x, 0), QPointF(x, max(0, self.height() - 16)))


class FButton(QWidget):
    """自绘按钮：悬停渐变、按压缩放、点击涟漪、SVG 图标"""

    clicked = pyqtSignal()

    def __init__(self, text="", icon=None, variant="secondary", parent=None,
                 height=36, radius=10, font_size=13, bold=False, icon_size=16):
        super().__init__(parent)
        self.t = LIGHT
        self._text = text
        self._icon = icon
        self._variant = variant
        self._radius = radius
        self._font_size = font_size
        self._bold = bold
        self._icon_size = icon_size
        self._hover = 0.0
        self._press = 0.0
        self._pressed_inside = False

        self.setFixedHeight(height)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)

        self._ha = QVariantAnimation(self)
        self._ha.setDuration(180)
        self._ha.setEasingCurve(QEasingCurve.OutCubic)
        self._ha.valueChanged.connect(self._on_hover)

        self._pa = QVariantAnimation(self)
        self._pa.setDuration(120)
        self._pa.setEasingCurve(QEasingCurve.OutCubic)
        self._pa.valueChanged.connect(self._on_press)

    # ---- public ----
    def apply_theme(self, t):
        self.t = t
        self.update()

    def setText(self, text):
        if text != self._text:
            self._text = text
            self.updateGeometry()
            self.update()

    def text(self):
        return self._text

    def setIcon(self, icon):
        self._icon = icon
        self.updateGeometry()
        self.update()

    def setVariant(self, variant):
        self._variant = variant
        self.update()

    # ---- animation ----
    def _anim_hover(self, target):
        self._ha.stop()
        self._ha.setStartValue(self._hover)
        self._ha.setEndValue(float(target))
        self._ha.setDuration(max(60, int(abs(target - self._hover) * 150)))
        self._ha.start()

    def _anim_press(self, target):
        self._pa.stop()
        self._pa.setStartValue(self._press)
        self._pa.setEndValue(float(target))
        self._pa.start()

    def _on_hover(self, v):
        self._hover = float(v)
        self.update()

    def _on_press(self, v):
        self._press = float(v)
        self.update()

    # ---- events ----
    def enterEvent(self, e):
        if self.isEnabled():
            self._anim_hover(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._anim_hover(0.0)
        self._pressed_inside = False
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.isEnabled():
            self._pressed_inside = True
            self.setFocus()
            self._anim_press(1.0)
            e.accept()
            return
        e.ignore()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._anim_press(0.0)
            if self._pressed_inside and self.isEnabled() and self.rect().contains(e.pos()):
                self.clicked.emit()
            self._pressed_inside = False
            e.accept()
            return
        e.ignore()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space) and self.isEnabled():
            self.clicked.emit()
            e.accept()
            return
        super().keyPressEvent(e)

    # ---- geometry ----
    def _font(self):
        return ui_font(self._font_size, QFont.DemiBold if self._bold else QFont.Normal)

    def sizeHint(self):
        fm = QFontMetrics(self._font())
        tw = fm.horizontalAdvance(self._text) if self._text else 0
        iw = self._icon_size + 7 if self._icon else 0
        pad = 26 if (self._text and self._icon) else 24
        return QSize(tw + iw + pad, self.height())

    # ---- paint ----
    def _colors(self):
        t = self.t
        v = self._variant
        if v == "primary":
            base, hov = QColor(t.primary_bg), QColor(t.primary_hover)
            border, fg = QColor(0, 0, 0, 0), QColor(t.primary_fg)
        elif v == "danger":
            base, hov = QColor(0, 0, 0, 0), QColor(t.danger_soft)
            border, fg = QColor(0, 0, 0, 0), QColor(t.danger)
        elif v == "ghost":
            base, hov = QColor(0, 0, 0, 0), QColor(t.hover_fill)
            border = QColor(0, 0, 0, 0)
            fg = mixc(t.accent, t.accent_hover, self._hover)
        elif v == "icon":
            base, hov = QColor(0, 0, 0, 0), QColor(t.hover_fill)
            border, fg = QColor(0, 0, 0, 0), mixc(t.text2, t.text, self._hover)
        elif v == "close":
            base, hov = QColor(0, 0, 0, 0), QColor(t.close_hover)
            border, fg = QColor(0, 0, 0, 0), mixc(t.text2, "#FFFFFF", self._hover)
        else:  # secondary
            base, hov = QColor(t.secondary_bg), QColor(t.secondary_hover)
            border, fg = QColor(0, 0, 0, 0), QColor(t.secondary_fg)
        return base, hov, border, fg

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        w, h = self.width(), self.height()
        enabled = self.isEnabled()

        scale = 1.0 - 0.018 * self._press
        p.translate(w / 2.0, h / 2.0)
        p.scale(scale, scale)
        p.translate(-w / 2.0, -h / 2.0)

        if enabled:
            base, hov, border, fg = self._colors()
            bg = mixc(base, hov, self._hover)
        else:
            bg = QColor(self.t.disabled_bg)
            border = QColor(self.t.disabled_border)
            fg = QColor(self.t.disabled_fg)

        r = QRectF(0.5, 0.5, w - 1, h - 1)
        path = QPainterPath()
        path.addRoundedRect(r, self._radius, self._radius)

        if border.alpha() > 0:
            p.setPen(QPen(border, 1))
        else:
            p.setPen(Qt.NoPen)
        if enabled and self._variant == "primary":
            grad = QLinearGradient(0, 0, 0, h)
            grad.setColorAt(0.0, mixc(bg, QColor("#FFFFFF"), 0.07))
            grad.setColorAt(1.0, bg)
            p.setBrush(QBrush(grad))
        else:
            p.setBrush(bg)
        p.drawPath(path)

        f = self._font()
        fm = QFontMetrics(f)
        tw = fm.horizontalAdvance(self._text) if self._text else 0
        isize = self._icon_size
        gap = 7 if (self._icon and self._text) else 0
        total = (isize if self._icon else 0) + gap + tw
        x = (w - total) / 2.0
        if self._icon:
            pm = icon_pixmap(self._icon, fg.name(), isize)
            p.drawPixmap(QPointF(x, (h - isize) / 2.0), pm)
            x += isize + gap
        if self._text:
            p.setFont(f)
            p.setPen(fg)
            p.drawText(QRectF(x, 0, tw + 4, h), Qt.AlignLeft | Qt.AlignVCenter, self._text)

        if self.hasFocus() and enabled:
            fr = r.adjusted(2.0, 2.0, -2.0, -2.0)
            fp = QPainterPath()
            fp.addRoundedRect(fr, self._radius, self._radius)
            fc = QColor(self.t.accent)
            fc.setAlpha(150)
            p.setPen(QPen(fc, 1))
            p.setBrush(Qt.NoBrush)
            p.drawPath(fp)


class StatusDot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self._kind = "warn"
        self._phase = 0.0
        self.setFixedSize(10, 10)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def set_kind(self, kind):
        self._kind = kind
        if kind == "busy":
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
            self._phase = 0.0
        self.update()

    def _tick(self):
        self._phase = (self._phase + 0.05) % 1.0
        self.update()

    def paintEvent(self, e):
        color = QColor({"ok": self.t.success, "warn": self.t.warn,
                        "busy": self.t.accent, "err": self.t.danger}.get(self._kind, self.t.warn))
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c = QPointF(self.width() / 2.0, self.height() / 2.0)
        if self._kind == "busy":
            ring = QColor(color)
            ring.setAlpha(int(70 * (1.0 - self._phase)))
            p.setPen(Qt.NoPen)
            p.setBrush(ring)
            rr = 2.5 + 2.6 * self._phase
            p.drawEllipse(c, rr, rr)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(c, 3.5, 3.5)


class ThemeSwitch(QWidget):
    changed = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self._dark = False
        self._pos = 0.0
        self.setFixedHeight(34)
        self.setCursor(Qt.PointingHandCursor)
        self._an = QVariantAnimation(self)
        self._an.setDuration(190)
        self._an.setEasingCurve(QEasingCurve.OutCubic)
        self._an.valueChanged.connect(self._on_anim)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def _on_anim(self, v):
        self._pos = float(v)
        self.update()

    def set_dark(self, dark, animate=True):
        target = 1.0 if dark else 0.0
        self._dark = dark
        self._an.stop()
        if animate:
            self._an.setStartValue(self._pos)
            self._an.setEndValue(target)
            self._an.start()
        else:
            self._pos = target
            self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            dark = e.pos().x() >= self.width() / 2
            if dark != self._dark:
                self.set_dark(dark, animate=True)
                self.changed.emit(dark)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.t
        w, h = self.width(), self.height()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t.switch_track))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 8, 8)

        pad = 2.0
        half = (w - pad * 2) / 2.0
        ind = QRectF(pad + self._pos * half, pad, half, h - pad * 2)
        p.setPen(QPen(QColor(t.switch_indicator_border), 1))
        p.setBrush(QColor(t.switch_indicator))
        p.drawRoundedRect(ind, 6, 6)

        f = ui_font(11, QFont.DemiBold)
        fm = QFontMetrics(f)
        for i, (name, label) in enumerate((("sun", "浅色"), ("moon", "深色"))):
            cx = pad + i * half + half / 2.0
            selected = (i == 1) if self._dark else (i == 0)
            col = QColor(t.switch_selected_fg) if selected else QColor(t.switch_unselected_fg)
            tw = fm.horizontalAdvance(label)
            isz = 13
            gap = 5
            total = isz + gap + tw
            x = cx - total / 2.0
            p.drawPixmap(QPointF(x, (h - isz) / 2.0), icon_pixmap(name, col.name(), isz))
            p.setFont(f)
            p.setPen(col)
            p.drawText(QRectF(x + isz + gap, 0, tw + 2, h), Qt.AlignLeft | Qt.AlignVCenter, label)


class TipRow(QWidget):
    def __init__(self, number, text, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self._n = number
        self._text = text
        self.setFixedHeight(30)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.t.accent_soft))
        p.drawEllipse(QPointF(10, self.height() / 2.0), 10, 10)
        f = ui_font(11, QFont.DemiBold)
        p.setFont(f)
        p.setPen(QColor(self.t.accent))
        p.drawText(QRectF(0, 0, 20, self.height()), Qt.AlignCenter, str(self._n))
        f2 = ui_font(12)
        p.setFont(f2)
        p.setPen(QColor(self.t.text2))
        fm = QFontMetrics(f2)
        txt = fm.elidedText(self._text, Qt.ElideRight, self.width() - 34)
        p.drawText(QRectF(30, 0, self.width() - 30, self.height()), Qt.AlignLeft | Qt.AlignVCenter, txt)


class CourseRow(QWidget):
    toggled = pyqtSignal(bool)
    open_requested = pyqtSignal()

    def __init__(self, name, cid, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self.name = name
        self.cid = cid
        self._checked = False
        self._cv = 0.0
        self._hover = 0.0
        self._pressed = False
        self.setFixedHeight(48)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)
        self.setToolTip(f"{name}\n{cid}\n点击行查看课件详情；点击左侧方框勾选")
        self._ha = QVariantAnimation(self)
        self._ha.setDuration(120)
        self._ha.setEasingCurve(QEasingCurve.OutCubic)
        self._ha.valueChanged.connect(self._on_hover)
        self._ca = QVariantAnimation(self)
        self._ca.setDuration(180)
        self._ca.setEasingCurve(QEasingCurve.OutCubic)
        self._ca.valueChanged.connect(self._on_check)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def _on_hover(self, v):
        self._hover = float(v)
        self.update()

    def _on_check(self, v):
        self._cv = float(v)
        self.update()

    def set_checked(self, checked, emit=True):
        checked = bool(checked)
        self._checked = checked
        self._ca.stop()
        self._ca.setStartValue(self._cv)
        self._ca.setEndValue(1.0 if checked else 0.0)
        self._ca.start()
        if emit:
            self.toggled.emit(checked)

    def is_checked(self):
        return self._checked

    def enterEvent(self, e):
        self._ha.stop()
        self._ha.setStartValue(self._hover)
        self._ha.setEndValue(1.0)
        self._ha.start()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._ha.stop()
        self._ha.setStartValue(self._hover)
        self._ha.setEndValue(0.0)
        self._ha.start()
        self._pressed = False
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._pressed = True
            e.accept()
            return
        e.ignore()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            if self._pressed and self.rect().contains(e.pos()):
                if e.pos().x() <= 46:
                    self.set_checked(not self._checked)
                else:
                    self.open_requested.emit()
            self._pressed = False
            e.accept()
            return
        e.ignore()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        w, h = self.width(), self.height()
        t = self.t

        if self._hover > 0.01:
            bg = QColor(t.row_hover)
            bg.setAlpha(int(255 * self._hover))
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(6, 3, w - 12, h - 6), 8, 8)

        p.setPen(QPen(QColor(t.separator), 1))
        p.drawLine(QPointF(48, h - 0.5), QPointF(w - 16, h - 0.5))

        bx = 16.0
        size = 20.0
        by = (h - size) / 2.0
        box = QRectF(bx, by, size, size)
        fill = QColor(t.accent)
        fill.setAlpha(int(255 * self._cv))
        border = mixc(t.check_border, t.accent, self._cv)
        p.setBrush(fill)
        p.setPen(QPen(border, 1.5))
        p.drawRoundedRect(box, 6, 6)

        if self._cv > 0.01:
            chk = QColor(255, 255, 255)
            chk.setAlpha(int(255 * self._cv))
            pen = QPen(chk, 2.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            path = QPainterPath()
            path.moveTo(bx + 5.0, by + 10.4)
            path.lineTo(bx + 8.5, by + 13.9)
            path.lineTo(bx + 15.0, by + 6.6)
            p.drawPath(path)

        name_font = ui_font(13)
        cid_font = ui_font(11)
        cfm = QFontMetrics(cid_font)
        cid_w = cfm.horizontalAdvance(self.cid)
        nfm = QFontMetrics(name_font)
        maxw = max(20, int(w - 48 - 14 - cid_w - 18))
        name = nfm.elidedText(self.name, Qt.ElideRight, maxw)
        p.setFont(name_font)
        p.setPen(QColor(t.text))
        p.drawText(QRectF(48, 0, maxw + 2, h), Qt.AlignLeft | Qt.AlignVCenter, name)
        p.setFont(cid_font)
        p.setPen(QColor(t.text3))
        p.drawText(QRectF(w - 14 - cid_w - 2, 0, cid_w + 2, h), Qt.AlignRight | Qt.AlignVCenter, self.cid)


class DetailRow(QWidget):
    """课程详情中的课件行"""

    def __init__(self, index, title, subtitle, downloaded, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self.index = index
        self.title = title
        self.subtitle = subtitle
        self.downloaded = downloaded
        self._hover = 0.0
        self.setFixedHeight(58)
        self.setAttribute(Qt.WA_Hover, True)
        self._ha = QVariantAnimation(self)
        self._ha.setDuration(120)
        self._ha.setEasingCurve(QEasingCurve.OutCubic)
        self._ha.valueChanged.connect(self._on_hover)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def _on_hover(self, v):
        self._hover = float(v)
        self.update()

    def enterEvent(self, e):
        self._ha.stop()
        self._ha.setStartValue(self._hover)
        self._ha.setEndValue(1.0)
        self._ha.start()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._ha.stop()
        self._ha.setStartValue(self._hover)
        self._ha.setEndValue(0.0)
        self._ha.start()
        super().leaveEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        w, h = self.width(), self.height()
        t = self.t

        if self._hover > 0.01:
            bg = QColor(t.row_hover)
            bg.setAlpha(int(255 * self._hover))
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(6, 3, w - 12, h - 6), 8, 8)

        p.setPen(QPen(QColor(t.separator), 1))
        p.drawLine(QPointF(48, h - 0.5), QPointF(w - 16, h - 0.5))

        idx_font = QFont("Consolas")
        idx_font.setPixelSize(10)
        p.setFont(idx_font)
        p.setPen(QColor(t.text3))
        p.drawText(QRectF(16, 0, 26, h), Qt.AlignLeft | Qt.AlignVCenter, f"{self.index:02d}")

        title_font = ui_font(13)
        sub_font = ui_font(11)
        tw = w - 48 - (86 if self.downloaded else 16)
        title = QFontMetrics(title_font).elidedText(self.title, Qt.ElideRight, max(20, tw))
        subtitle = QFontMetrics(sub_font).elidedText(self.subtitle, Qt.ElideRight, max(20, tw))
        p.setFont(title_font)
        p.setPen(QColor(t.text))
        p.drawText(QRectF(48, 9, tw, 21), Qt.AlignLeft | Qt.AlignVCenter, title)
        p.setFont(sub_font)
        p.setPen(QColor(t.text2))
        p.drawText(QRectF(48, 30, tw, 18), Qt.AlignLeft | Qt.AlignVCenter, subtitle)

        if self.downloaded:
            tag = QRectF(w - 76, (h - 22) / 2.0, 60, 22)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(t.success_soft))
            p.drawRoundedRect(tag, 11, 11)
            p.setFont(ui_font(10, QFont.DemiBold))
            p.setPen(QColor(t.success))
            p.drawText(tag, Qt.AlignCenter, "已下载")


class ProgressBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.t = LIGHT
        self._ratio = 0.0
        self.setFixedHeight(6)
        self._an = QVariantAnimation(self)
        self._an.setDuration(280)
        self._an.setEasingCurve(QEasingCurve.OutCubic)
        self._an.valueChanged.connect(self._on_anim)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def _on_anim(self, v):
        self._ratio = float(v)
        self.update()

    def set_value(self, cur, total, animate=True):
        target = 0.0 if not total else max(0.0, min(1.0, cur / total))
        self._an.stop()
        if animate:
            self._an.setStartValue(self._ratio)
            self._an.setEndValue(target)
            self._an.start()
        else:
            self._ratio = target
            self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.t.track))
        p.drawRoundedRect(QRectF(0, 0, w, h), h / 2.0, h / 2.0)
        if self._ratio > 0.001:
            fw = max(h, w * self._ratio)
            p.setBrush(QColor(self.t.accent))
            p.drawRoundedRect(QRectF(0, 0, fw, h), h / 2.0, h / 2.0)


# ============================ 主窗口 ============================

class TitleBar(QWidget):
    def __init__(self, win):
        super().__init__(win)
        self.t = LIGHT
        self.setFixedHeight(52)
        self._drag = None
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 0, 12, 0)
        lay.setSpacing(0)

        self._logo = LogoMark(24)
        lay.addWidget(self._logo)
        lay.addSpacing(12)

        title = QLabel("长江雨课堂 PPT 批量下载器（重制）")
        title.setObjectName("TitleText")
        title.setStyleSheet("font-size: 13px; font-weight: 600;")
        lay.addWidget(title)
        lay.addStretch(1)

        self._min = FButton("", "min", "icon", height=30, radius=6, icon_size=14)
        self._min.setFixedSize(36, 30)
        self._min.setToolTip("最小化")
        self._min.clicked.connect(lambda: self.window().showMinimized())
        lay.addWidget(self._min)

        self._close = FButton("", "close", "close", height=30, radius=6, icon_size=14)
        self._close.setFixedSize(36, 30)
        self._close.setToolTip("关闭")
        self._close.clicked.connect(lambda: self.window().close())
        lay.addWidget(self._close)

    def apply_theme(self, t):
        self.t = t
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setPen(QPen(QColor(self.t.separator), 1))
        y = self.height() - 0.5
        p.drawLine(QPointF(0, y), QPointF(self.width(), y))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            wh = self.window().windowHandle()
            if wh is not None and hasattr(wh, "startSystemMove"):
                wh.startSystemMove()
                e.accept()
                return
            self._drag = (e.globalPos(), self.window().frameGeometry().topLeft())
            e.accept()
            return
        e.ignore()

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            delta = e.globalPos() - self._drag[0]
            self.window().move(self._drag[1] + delta)

    def mouseReleaseEvent(self, e):
        self._drag = None


class CookieDialog(QDialog):
    def __init__(self, parent, theme, stylesheet):
        super().__init__(parent)
        self.t = theme
        self._cookie = ""
        self._uid = ""
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setModal(True)
        self.setFixedSize(560, 430)
        self.setStyleSheet(stylesheet)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        self._panel = Surface(self)
        self._panel.t = theme
        outer.addWidget(self._panel)
        sh = QGraphicsDropShadowEffect(self._panel)
        sh.setBlurRadius(32)
        sh.setOffset(0, 10)
        sh.setColor(QColor(0, 0, 0, 70))
        self._panel.setGraphicsEffect(sh)

        lay = QVBoxLayout(self._panel)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("手动粘贴 Cookie")
        title.setStyleSheet("font-size: 15px; font-weight: 600;")
        head.addWidget(title)
        head.addStretch(1)
        btn_close = FButton("", "close", "close", height=28, radius=8, icon_size=14)
        btn_close.setFixedSize(28, 28)
        btn_close.clicked.connect(self.reject)
        head.addWidget(btn_close)
        lay.addLayout(head)

        lay.addSpacing(8)
        desc = QLabel("一键登录不可用时，请在浏览器中登录，按 F12 复制 Cookie 后粘贴到下方。")
        desc.setObjectName("Muted")
        desc.setWordWrap(True)
        lay.addWidget(desc)

        lay.addSpacing(10)
        self._edit = QPlainTextEdit()
        self._edit.setFixedHeight(132)
        self._edit.setFont(QFont("Consolas", 9))
        self._edit.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        lay.addWidget(self._edit)

        self._err = QLabel("")
        self._err.setStyleSheet(f"color: {theme.danger}; font-size: 11px;")
        self._err.setVisible(False)
        lay.addSpacing(4)
        lay.addWidget(self._err)

        lay.addSpacing(10)
        row = QHBoxLayout()
        row.setSpacing(8)
        lab = QLabel("学校 ID")
        lab.setObjectName("Muted")
        row.addWidget(lab)
        self._uid_edit = QLineEdit()
        self._uid_edit.setFixedSize(150, 34)
        row.addWidget(self._uid_edit)
        hint = QLabel("可留空，自动从 Cookie 识别")
        hint.setObjectName("Small")
        row.addWidget(hint)
        row.addStretch(1)
        lay.addLayout(row)

        lay.addStretch(1)
        btns = QHBoxLayout()
        btns.setSpacing(10)
        btns.addStretch(1)
        cancel = FButton("取消", None, "ghost", height=36, radius=10)
        cancel.setFixedWidth(88)
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        ok = FButton("保存", None, "primary", height=36, radius=10, bold=True)
        ok.setFixedWidth(100)
        ok.clicked.connect(self._accept)
        btns.addWidget(ok)
        lay.addLayout(btns)

        self._load_saved()
        for w in self.findChildren(QWidget):
            fn = getattr(w, "apply_theme", None)
            if callable(fn):
                fn(theme)

        if parent is not None:
            g = parent.geometry()
            self.move(g.center().x() - self.width() // 2,
                      g.center().y() - self.height() // 2)
        self._edit.setFocus()

    def _load_saved(self):
        try:
            d = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            self._edit.setPlainText(d.get("cookie", ""))
            self._uid_edit.setText(d.get("uid", ""))
        except Exception:
            pass

    def _accept(self):
        raw = self._edit.toPlainText().strip()
        if not raw:
            self._err.setText("请输入 Cookie 后再保存")
            self._err.setVisible(True)
            return
        self._cookie = raw
        self._uid = self._uid_edit.text().strip()
        self.accept()

    def values(self):
        return self._cookie, self._uid

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.pos().y() < 78:
            wh = self.windowHandle()
            if wh is not None and hasattr(wh, "startSystemMove"):
                wh.startSystemMove()
                return
        super().mousePressEvent(e)


class MainWindow(QWidget):
    log_sig = pyqtSignal(str)
    prog_sig = pyqtSignal(int, int, str)
    done_sig = pyqtSignal()
    courses_sig = pyqtSignal(object)
    login_sig = pyqtSignal(str, object)
    login_state_sig = pyqtSignal(str, str)
    login_ok_sig = pyqtSignal(str, str)
    login_fail_sig = pyqtSignal(str)
    detail_sig = pyqtSignal(int, object, str)

    def __init__(self):
        super().__init__()
        self.t = LIGHT
        self._dark = bool(load_settings().get("theme") == "dark")
        self.eng = Engine()
        self._rows = []
        self._busy = False
        self._refreshing = False
        self._closing = False
        self._toast = None
        self._logging_in = False
        self._login_cancel = False
        self._login_proc = None
        self._login_port = 0
        self._logged_in = False
        self._detail_token = 0
        self._status_kind = "warn"

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle("长江雨课堂 PPT 批量下载器（重制）")
        self.setWindowIcon(QIcon(self._app_icon()))

        scr = QApplication.primaryScreen().availableGeometry()
        w = min(900, max(760, scr.width() - 16))
        h = min(760, max(540, scr.height() - 16))
        self._compact = h < 700
        self.setFixedSize(w, h)
        self.move(scr.center().x() - w // 2, scr.center().y() - h // 2)

        self._build()
        self._connect()
        self.apply_theme(self._dark, persist=False, animate=False)

    # ---------- 图标 ----------
    def _app_icon(self):
        pm = QPixmap(128, 128)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        draw_logo(p, QRectF(4, 4, 120, 120), LIGHT.accent)
        p.end()
        return pm

    # ---------- 布局 ----------
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        self._surface = Surface()
        outer.addWidget(self._surface)
        sh = QGraphicsDropShadowEffect(self._surface)
        sh.setBlurRadius(36)
        sh.setOffset(0, 12)
        sh.setColor(QColor(*LIGHT.shadow))
        self._surface.setGraphicsEffect(sh)
        self._shadow = sh

        root = QVBoxLayout(self._surface)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._titlebar = TitleBar(self)
        root.addWidget(self._titlebar)

        body = QWidget()
        bl = QHBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        root.addWidget(body, 1)

        bl.addWidget(self._build_rail())

        main_wrap = QWidget()
        mw = QVBoxLayout(main_wrap)
        if self._compact:
            mw.setContentsMargins(20, 16, 20, 20)
        else:
            mw.setContentsMargins(32, 24, 32, 28)
        mw.setSpacing(0)
        mw.addWidget(self._build_main())
        bl.addWidget(main_wrap, 1)

    def _section(self, text):
        lab = QLabel(text)
        lab.setObjectName("Section")
        lab.setFont(ui_font(11, QFont.DemiBold))
        return lab

    def _build_rail(self):
        rail = Sidebar()
        rail.setFixedWidth(248 if self._compact else 280)
        v = QVBoxLayout(rail)
        if self._compact:
            v.setContentsMargins(18, 18, 18, 18)
            v.setSpacing(14)
        else:
            v.setContentsMargins(24, 24, 24, 24)
            v.setSpacing(18)

        btn_w = 176 if self._compact else 200

        # 账号卡
        acc = Card()
        acc.setFixedHeight(190)
        av = QVBoxLayout(acc)
        av.setContentsMargins(16, 16, 16, 16)
        av.setSpacing(0)
        av.addWidget(self._section("账号"))
        av.addSpacing(8)

        st_row = QHBoxLayout()
        st_row.setSpacing(8)
        self._dot = StatusDot()
        st_row.addWidget(self._dot)
        self._status_lbl = QLabel("检测中…")
        self._status_lbl.setFont(ui_font(15, QFont.DemiBold))
        st_row.addWidget(self._status_lbl)
        st_row.addStretch(1)
        av.addLayout(st_row)

        av.addSpacing(4)
        self._sid_lbl = QLabel("学校 ID · —")
        self._sid_lbl.setObjectName("Small")
        av.addWidget(self._sid_lbl)
        av.addSpacing(14)

        self._one_btn = FButton("一键登录", "globe", "primary", height=36)
        self._one_btn.setFixedWidth(btn_w)
        self._one_btn.setToolTip("自动打开浏览器，扫码后自动获取 Cookie")
        self._one_btn.clicked.connect(self._one_click_login)
        av.addWidget(self._one_btn)
        av.addSpacing(8)

        self._paste_btn = FButton("粘贴 Cookie", "clipboard", "secondary", height=36)
        self._paste_btn.setFixedWidth(btn_w)
        self._paste_btn.setToolTip("自动登录不可用时，手动粘贴 Cookie")
        self._paste_btn.clicked.connect(self._paste_cookie)
        av.addWidget(self._paste_btn)
        v.addWidget(acc)

        # 使用提示
        tips = Card()
        tips.setFixedHeight(160)
        tv = QVBoxLayout(tips)
        tv.setContentsMargins(16, 16, 16, 14)
        tv.setSpacing(0)
        tv.addWidget(self._section("使用提示"))
        tv.addSpacing(10)
        for i, text in enumerate(("点击「一键登录」扫码", "勾选要下载的课程", "点击「开始下载」"), 1):
            tv.addWidget(TipRow(i, text))
        v.addWidget(tips)
        if self._compact:
            tips.setVisible(False)

        # 外观（上移，紧跟在提示卡之后）
        look = Card()
        look.setFixedHeight(94)
        lv = QVBoxLayout(look)
        lv.setContentsMargins(16, 14, 16, 14)
        lv.setSpacing(8)
        lv.addWidget(self._section("外观"))
        self._theme_switch = ThemeSwitch()
        self._theme_switch.changed.connect(lambda d: self.apply_theme(d, persist=True, animate=True))
        lv.addWidget(self._theme_switch)
        v.addWidget(look)

        v.addStretch(1)

        credit = QLabel(
            "致谢：本项目基于 @PanSomeone\n"
            "开源项目二次创作\n"
            "原项目仓库地址：\n"
            "https://github.com/PanSomeone/\n"
            "ChangJiangPPT-Achiever"
        )
        credit.setObjectName("Small")
        credit.setWordWrap(True)
        credit.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        credit.setFixedHeight(76)
        v.addWidget(credit)
        return rail

    def _build_main(self):
        container = QWidget()
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._stack = QStackedWidget()
        outer.addWidget(self._stack)

        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12 if self._compact else 16)

        # 头部
        head = QWidget()
        hv = QHBoxLayout(head)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.setSpacing(8)
        h1 = QLabel("选择课程")
        h1.setObjectName("H1")
        hv.addWidget(h1)
        self._count = QLabel("0 个课程")
        self._count.setObjectName("Pill")
        hv.addWidget(self._count)
        hv.addStretch(1)

        self._refresh_btn = FButton("刷新", "refresh", "ghost", height=30, font_size=12)
        self._refresh_btn.clicked.connect(self._refresh)
        hv.addWidget(self._refresh_btn)
        self._all_btn = FButton("全选", "select", "ghost", height=30, font_size=12)
        self._all_btn.setToolTip("全选 / 取消全选")
        self._all_btn.clicked.connect(self._toggle_select_all)
        hv.addWidget(self._all_btn)
        v.addWidget(head)

        # 课程列表
        course = Card()
        course.setMinimumHeight(100 if self._compact else 120)
        cv = QVBoxLayout(course)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.viewport().setAutoFillBackground(False)
        self._course_host = QWidget()
        self._course_layout = QVBoxLayout(self._course_host)
        self._course_layout.setContentsMargins(0, 0, 0, 0)
        self._course_layout.setSpacing(0)
        self._scroll.setWidget(self._course_host)
        cv.addWidget(self._scroll)
        v.addWidget(course, 3)

        # 保存位置
        out = QWidget()
        oh = QHBoxLayout(out)
        oh.setContentsMargins(0, 0, 0, 0)
        oh.setSpacing(12)
        lab = QLabel("保存位置")
        lab.setObjectName("Muted")
        lab.setFixedWidth(56)
        oh.addWidget(lab)
        self._od = QLineEdit()
        self._od.setFixedHeight(38)
        self._od.setText(str(DEFAULT_OUTPUT_DIR))
        self._od.setCursorPosition(0)
        self._od.setStyleSheet("font-size: 12px;")
        self._od.setToolTip(str(DEFAULT_OUTPUT_DIR))
        oh.addWidget(self._od, 1)
        browse = FButton("浏览", "folder", "secondary", height=38, icon_size=15)
        browse.setFixedWidth(96)
        browse.clicked.connect(self._browse)
        oh.addWidget(browse)
        v.addWidget(out)

        # 进度
        prog = Card()
        pv = QVBoxLayout(prog)
        pv.setContentsMargins(20, 14, 20, 14)
        pv.setSpacing(10)
        self._bar = ProgressBar()
        pv.addWidget(self._bar)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        self._prog_status = QLabel("就绪")
        self._prog_status.setObjectName("Muted")
        prow.addWidget(self._prog_status, 1)
        self._prog_meta = QLabel("")
        self._prog_meta.setFont(ui_font(11, QFont.DemiBold))
        prow.addWidget(self._prog_meta)
        pv.addLayout(prow)
        v.addWidget(prog)

        # 操作栏（位于日志上方，避免关键操作贴近窗口底部）
        act = QWidget()
        ah = QHBoxLayout(act)
        ah.setContentsMargins(0, 0, 0, 0)
        ah.setSpacing(12)
        self._start_btn = FButton("开始下载", "download", "primary", height=44,
                                  font_size=13, bold=True, icon_size=17)
        self._start_btn.setFixedWidth(152)
        self._start_btn.clicked.connect(self._toggle_start)
        ah.addWidget(self._start_btn)

        self._stop_btn = FButton("停止", "stop", "danger", height=44,
                                 font_size=13, icon_size=15)
        self._stop_btn.setFixedWidth(104)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._stop)
        ah.addWidget(self._stop_btn)
        ah.addStretch(1)

        hint = QLabel("支持断点续传 · 内容指纹去重")
        hint.setObjectName("Small")
        ah.addWidget(hint)
        v.addWidget(act)

        # 日志
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setFont(QFont("Consolas", 9))
        self._log_view.setMinimumHeight(76 if self._compact else 90)
        self._log_view.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self._log_view.document().setMaximumBlockCount(2000)
        v.addWidget(self._log_view, 2)

        self._stack.addWidget(page)
        self._stack.addWidget(self._build_detail_page())
        return container

    def _build_detail_page(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(16)

        head = QHBoxLayout()
        head.setSpacing(12)
        back = FButton("返回课程", "back", "ghost", height=30, font_size=12)
        back.clicked.connect(self._back_to_courses)
        head.addWidget(back)
        self._detail_title = QLabel("课程详情")
        self._detail_title.setObjectName("H1")
        head.addWidget(self._detail_title)
        self._detail_count = QLabel("")
        self._detail_count.setObjectName("Pill")
        head.addWidget(self._detail_count)
        head.addStretch(1)
        v.addLayout(head)

        card = Card()
        card.setMinimumHeight(200)
        cv = QVBoxLayout(card)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        self._detail_scroll = QScrollArea()
        self._detail_scroll.setWidgetResizable(True)
        self._detail_scroll.setFrameShape(QScrollArea.NoFrame)
        self._detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._detail_scroll.viewport().setAutoFillBackground(False)
        self._detail_host = QWidget()
        self._detail_layout = QVBoxLayout(self._detail_host)
        self._detail_layout.setContentsMargins(0, 0, 0, 0)
        self._detail_layout.setSpacing(0)
        self._detail_scroll.setWidget(self._detail_host)
        cv.addWidget(self._detail_scroll)
        v.addWidget(card, 1)
        return page

    def _connect(self):
        self.log_sig.connect(self._append_log)
        self.prog_sig.connect(self._on_prog)
        self.done_sig.connect(self._on_done)
        self.courses_sig.connect(self._on_courses)
        self.login_sig.connect(self._on_login)
        self.login_state_sig.connect(self._on_login_state)
        self.login_ok_sig.connect(self._on_login_ok)
        self.login_fail_sig.connect(self._on_login_fail)
        self.detail_sig.connect(self._on_detail)

    # ---------- 主题 ----------
    def apply_theme(self, dark, persist=True, animate=True):
        self._dark = bool(dark)
        self.t = DARK if dark else LIGHT
        for w in self.findChildren(QWidget):
            if w is self:
                continue
            fn = getattr(w, "apply_theme", None)
            if callable(fn):
                fn(self.t)
        self.setStyleSheet(self._stylesheet())
        self._theme_switch.set_dark(self._dark, animate=animate)
        self._shadow.setColor(QColor(*self.t.shadow))
        self._restyle_status()
        self.update()
        if persist:
            save_settings({"theme": "dark" if self._dark else "light"})

    def _stylesheet(self):
        t = self.t
        return f"""
QWidget {{ font-family: "SF Pro Text", "SF Pro Display", "Helvetica Neue", "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei"; color: {t.text}; }}
QLabel {{ background: transparent; font-size: 13px; }}
QLabel#H1 {{ font-size: 22px; font-weight: 600; color: {t.text}; }}
QLabel#Section {{ font-size: 11px; font-weight: 600; color: {t.text2}; }}
QLabel#Muted {{ font-size: 12px; color: {t.text2}; }}
QLabel#Small {{ font-size: 10px; color: {t.text3}; }}
QLabel#Pill {{ font-size: 11px; font-weight: 600; color: {t.accent}; background: {t.accent_soft}; border: none; border-radius: 10px; padding: 2px 8px; }}
QLineEdit {{ background: {t.field}; border: 1px solid {t.field}; border-radius: 8px; padding: 0 12px; color: {t.text}; font-size: 12px; selection-background-color: {t.accent}; }}
QLineEdit:focus {{ border: 1px solid {t.accent}; }}
QPlainTextEdit {{ background: {t.log_bg}; border: 1px solid {t.card_border}; border-radius: 12px; color: {t.log_text}; font-family: Consolas, "Cascadia Mono", "Courier New", monospace; font-size: 11px; padding: 10px; selection-background-color: {t.accent}; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {t.scroll}; border-radius: 4px; min-height: 28px; }}
QScrollBar::handle:vertical:hover {{ background: {t.scroll_hover}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; background: transparent; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QToolTip {{ background: {t.tooltip_bg}; color: {t.tooltip_text}; border: 1px solid {t.card_border}; border-radius: 6px; padding: 6px 9px; font-size: 11px; }}
"""

    def _restyle_status(self):
        colors = {"ok": self.t.success, "warn": self.t.warn, "busy": self.t.accent, "err": self.t.danger}
        self._status_lbl.setStyleSheet(
            f"color: {colors.get(self._status_kind, self.t.warn)}; font-size: 15px; font-weight: 600;")

    # ---------- 状态 / 课程 ----------
    def _set_status(self, text, kind):
        self._status_kind = kind
        self._status_lbl.setText(text)
        self._dot.set_kind(kind)
        self._restyle_status()

    def _clear_courses(self):
        while self._course_layout.count():
            item = self._course_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._rows = []

    def _render_courses(self, xs, empty_msg=None):
        self._clear_courses()
        if not xs:
            lab = QLabel(empty_msg or "未找到课程")
            lab.setObjectName("Muted")
            lab.setAlignment(Qt.AlignCenter)
            lab.setMinimumHeight(120)
            self._course_layout.addWidget(lab)
            self._course_layout.addStretch(1)
            self._count.setText("0 个课程")
            return
        for c in xs:
            cid = str(c.get("classroom_id", "?"))
            nm = c.get("name", c.get("course_name", "?"))
            row = CourseRow(nm, cid)
            row.apply_theme(self.t)
            row.toggled.connect(lambda _v: self._update_count())
            row.open_requested.connect(lambda r=row: self._open_course(r))
            self._course_layout.addWidget(row)
            self._rows.append(row)
        self._course_layout.addStretch(1)
        self._update_count()

    def _update_count(self):
        total = len(self._rows)
        if total == 0:
            self._count.setText("0 个课程")
        else:
            n = sum(1 for r in self._rows if r.is_checked())
            self._count.setText(f"已选 {n} / {total}")

    def _toggle_select_all(self):
        if not self._rows:
            return
        all_checked = all(r.is_checked() for r in self._rows)
        for r in self._rows:
            r.set_checked(not all_checked, emit=False)
        self._update_count()

    # ---------- 课程详情 ----------
    def _clear_detail(self):
        while self._detail_layout.count():
            item = self._detail_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _detail_empty(self, text):
        lab = QLabel(text)
        lab.setObjectName("Muted")
        lab.setAlignment(Qt.AlignCenter)
        lab.setMinimumHeight(140)
        self._detail_layout.addWidget(lab)
        self._detail_layout.addStretch(1)

    def _output_dir(self):
        value = self._od.text().strip()
        return Path(value).expanduser() if value else DEFAULT_OUTPUT_DIR

    def _course_dir(self, row):
        root = self._output_dir()

        def folder_name(course):
            name = self.eng.saf("".join(c if ord(c) >= 32 else "_" for c in course.name))
            name = name.lstrip(".").strip().rstrip(". ")
            if sys.platform == "win32" and PureWindowsPath(name).is_reserved():
                name = f"_{name}"
            return name or f"课程 {course.cid}"

        name = folder_name(row)
        key = unicodedata.normalize("NFD", name).casefold()
        if any(other.cid != row.cid and
               unicodedata.normalize("NFD", folder_name(other)).casefold() == key
               for other in self._rows):
            name = f"{name} ({row.cid})"
        return root / name

    def _open_course(self, row):
        if self._busy:
            self.toast("下载进行中，请结束后再查看详情", "error")
            return
        self._detail_token += 1
        token = self._detail_token
        name = row.name
        fm = QFontMetrics(ui_font(22, QFont.DemiBold))
        self._detail_title.setText(fm.elidedText(name, Qt.ElideRight, 360))
        self._detail_title.setToolTip(name)
        self._detail_count.setText("加载中…")
        self._clear_detail()
        self._detail_empty("正在读取课件…")
        self._stack.setCurrentIndex(1)
        threading.Thread(target=self._detail_worker,
                         args=(row.cid, token, self._course_dir(row)), daemon=True).start()

    def _back_to_courses(self):
        self._detail_token += 1
        self._stack.setCurrentIndex(0)

    def _detail_worker(self, cid, token, base):
        items = []
        err = ""
        try:
            if not self.eng.base:
                self.eng.detect()
            self.eng.s = self.eng.mk()
            lessons = self.eng.lessons(cid)
            for lesson in lessons:
                lid = lesson.get("courseware_id", "")
                lt = lesson.get("title", "?")
                for p in self.eng.pres(lid):
                    title = p.get("title") or lt
                    fn = self.eng.saf(title) + ".pdf"
                    items.append((title, lt, (base / fn).exists()))
            if not items:
                err = "该课程暂无课件" if lessons else "该课程暂无课时"
        except Exception:
            items = []
            err = "读取失败，请稍后重试"
        self.detail_sig.emit(token, items, err)

    def _on_detail(self, token, items, err):
        if token != self._detail_token or self._stack.currentIndex() != 1:
            return
        self._clear_detail()
        if not items:
            self._detail_count.setText("0 个课件")
            self._detail_empty(err or "暂无课件")
            return
        self._detail_count.setText(f"{len(items)} 个课件")
        for i, (title, sub, downloaded) in enumerate(items, 1):
            row = DetailRow(i, title, sub, downloaded)
            row.apply_theme(self.t)
            self._detail_layout.addWidget(row)
        self._detail_layout.addStretch(1)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "选择保存目录", str(self._output_dir()))
        if d:
            self._od.setText(d)
            self._od.setCursorPosition(0)
            self._od.setToolTip(d)

    # ---------- 登录 ----------
    def startup(self):
        self._cleanup_login_profiles()
        self._check_login()

    def _check_login(self):
        if self.eng.load():
            self._logged_in = True
            self._apply_login_buttons()
            self._set_status("正在连接…", "busy")
            self._render_courses([], "正在加载课程…")
            self._count.setText("加载中…")
            threading.Thread(target=self._check_worker, daemon=True).start()
        else:
            self._logged_in = False
            self._apply_login_buttons()
            self._set_status("未配置 Cookie", "warn")
            self._sid_lbl.setText("学校 ID · —")
            self._render_courses([], "请先点击「一键登录」")
            if not CONFIG_FILE.exists():
                try:
                    CONFIG_FILE.write_text('{"cookie":"","uid":""}', encoding="utf-8")
                except Exception:
                    pass

    def _check_worker(self):
        self._refresh_worker()

    def _refresh(self):
        if self._refreshing or self._busy:
            return
        if not self.eng.cookies:
            self.toast("请先点击「一键登录」", "error")
            return
        self._refreshing = True
        self._refresh_btn.setEnabled(False)
        self._count.setText("加载中…")
        threading.Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self):
        try:
            self.eng.detect()
        except Exception:
            self.eng.auth_ok = None
        self.login_sig.emit(self.eng.uid or "", self.eng.auth_ok)
        if self.eng.auth_ok is False:
            self.courses_sig.emit([])
            return
        try:
            self.eng.s = self.eng.mk()
            xs = self.eng.courses()
        except Exception:
            xs = []
        self.courses_sig.emit(xs)

    def _apply_login_buttons(self):
        if self._logging_in:
            return
        if self._busy:
            self._one_btn.setEnabled(False)
            self._paste_btn.setEnabled(False)
            self._one_btn.setCursor(Qt.ArrowCursor)
            self._paste_btn.setCursor(Qt.ArrowCursor)
            return
        if self._logged_in:
            self._one_btn.setText("已登录")
            self._one_btn.setIcon("check")
            self._one_btn.setVariant("secondary")
            self._one_btn.setEnabled(False)
            self._paste_btn.setEnabled(False)
            self._one_btn.setCursor(Qt.ArrowCursor)
            self._paste_btn.setCursor(Qt.ArrowCursor)
        else:
            self._one_btn.setText("一键登录")
            self._one_btn.setIcon("globe")
            self._one_btn.setVariant("primary")
            self._one_btn.setEnabled(True)
            self._paste_btn.setEnabled(True)
            self._one_btn.setCursor(Qt.PointingHandCursor)
            self._paste_btn.setCursor(Qt.PointingHandCursor)

    def _on_login(self, uid, auth):
        if auth is True:
            self._logged_in = True
            self._set_status("已连接", "ok")
            self._sid_lbl.setText("学校 ID · " + (uid if uid else "未获取"))
        elif auth is False:
            self._logged_in = False
            self._set_status("登录已失效", "err")
            self._sid_lbl.setText("学校 ID · —")
            self._render_courses([], "登录已失效，请点击「一键登录」")
        else:
            if self._logged_in:
                self._set_status("连接失败，请稍后重试", "warn")
            else:
                self._set_status("未连接", "warn")
        self._apply_login_buttons()

    def _on_courses(self, xs):
        self._refreshing = False
        self._refresh_btn.setEnabled(not self._busy)
        if isinstance(xs, list) and xs:
            self._render_courses(xs)
        else:
            msg = "未找到课程" if self._logged_in else "登录已失效，请点击「一键登录」"
            self._render_courses([], msg)

    def _paste_cookie(self):
        dlg = CookieDialog(self, self.t, self.styleSheet())
        if dlg.exec_() == QDialog.Accepted:
            raw, uid = dlg.values()
            try:
                self.eng.save(raw, uid)
            except Exception as e:
                self._append_log(f"[保存失败] {e}")
                self.toast("Cookie 保存失败", "error")
                return
            self._append_log("[Cookie已保存]")
            self._check_login()

    def _one_click_login(self):
        """一键登录：启动 Chrome/Edge，扫码后自动提取 Cookie"""
        if self._logging_in:
            self._login_cancel = True
            self._set_status("正在取消登录…", "busy")
            return
        if self._busy:
            self.toast("下载进行中，请结束后再登录", "error")
            return
        browser = _find_browser()
        if not browser:
            self.toast("未检测到 Chrome / Edge，请使用「粘贴 Cookie」", "error")
            self._append_log("[未找到 Chrome / Edge 浏览器]")
            return
        self._logging_in = True
        self._login_cancel = False
        self._set_login_ui(True)
        self._append_log("[正在启动浏览器，请扫码登录…]")
        threading.Thread(target=self._login_worker, args=(browser,), daemon=True).start()

    def _login_worker(self, browser):
        profile = APP_DIR / f".login_profile_{os.getpid()}_{int(time.time())}"
        proc = None
        cdp = None
        try:
            port = _free_port()
            self._login_port = port
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = subprocess.Popen(
                [browser,
                 f"--remote-debugging-port={port}",
                 f"--user-data-dir={profile}",
                 "--no-first-run",
                 "--no-default-browser-check",
                 "--disable-popup-blocking",
                 LOGIN_URL],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            self._login_proc = proc
            self.login_state_sig.emit("正在打开登录页…", "busy")

            base = f"http://127.0.0.1:{port}"
            sess = requests.Session()
            sess.trust_env = False
            ver = None
            for _ in range(60):
                if self._login_cancel:
                    raise _LoginCancelled()
                if proc.poll() is not None:
                    raise RuntimeError("浏览器启动失败")
                try:
                    ver = sess.get(base + "/json/version", timeout=1).json()
                    break
                except Exception:
                    time.sleep(0.5)
            if not ver:
                raise RuntimeError("无法连接浏览器")

            cdp = _CDP(ver["webSocketDebuggerUrl"])
            self.login_state_sig.emit("等待扫码登录…", "busy")
            self.log_sig.emit("[请在浏览器中扫码登录，已自动检测]")

            deadline = time.time() + 300
            while time.time() < deadline:
                if self._login_cancel:
                    raise _LoginCancelled()
                if proc.poll() is not None:
                    raise RuntimeError("浏览器已关闭")
                try:
                    res = cdp.call("Storage.getCookies")
                except Exception:
                    if proc.poll() is not None:
                        raise RuntimeError("浏览器已关闭")
                    raise
                cookie_str, uid, ok = _yuketang_cookie_string(res.get("cookies", []))
                if ok:
                    self.login_ok_sig.emit(cookie_str, uid)
                    return
                time.sleep(1.5)
            raise RuntimeError("登录超时，请重试")
        except _LoginCancelled:
            self.login_fail_sig.emit("已取消登录")
        except Exception as e:
            msg = str(e) or "登录失败"
            if "登录超时" in msg:
                msg = "登录超时，请重试"
            self.login_fail_sig.emit(msg)
        finally:
            if cdp is not None:
                try:
                    cdp.call("Browser.close", timeout=2)
                except Exception:
                    pass
                cdp.close()
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            self._login_proc = None
            time.sleep(0.4)
            for _ in range(5):
                shutil.rmtree(profile, ignore_errors=True)
                if not profile.exists():
                    break
                time.sleep(0.3)

    def _cleanup_login_profiles(self):
        try:
            for p in APP_DIR.glob(".login_profile_*"):
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass

    def _set_login_ui(self, active):
        if active:
            self._one_btn.setText("取消登录")
            self._one_btn.setIcon("close")
            self._one_btn.setVariant("secondary")
            self._one_btn.setEnabled(True)
            self._paste_btn.setEnabled(False)
            self._start_btn.setEnabled(False)
            self._stop_btn.setEnabled(False)
            self._refresh_btn.setEnabled(False)
            self._all_btn.setEnabled(False)
        else:
            self._set_idle_state()

    def _status_from_config(self):
        has_cookie = False
        try:
            has_cookie = CONFIG_FILE.exists() and bool(self.eng.load())
        except Exception:
            pass
        if has_cookie and self._logged_in:
            self._set_status("已连接", "ok")
            self._sid_lbl.setText("学校 ID · " + (self.eng.uid or "未获取"))
        elif has_cookie:
            self._set_status("登录已失效", "err")
            self._sid_lbl.setText("学校 ID · —")
        else:
            self._logged_in = False
            self._set_status("未配置 Cookie", "warn")
            self._sid_lbl.setText("学校 ID · —")
        self._apply_login_buttons()

    def _on_login_state(self, text, kind):
        if self._closing:
            return
        self._set_status(text, kind)

    def _on_login_ok(self, cookie, uid):
        if self._closing:
            return
        self._logging_in = False
        self._login_cancel = False
        self._logged_in = True
        self._set_login_ui(False)
        try:
            self.eng.save(cookie, uid)
        except Exception as e:
            self._logged_in = False
            self._apply_login_buttons()
            self._append_log(f"[保存失败] {e}")
            self.toast("Cookie 保存失败", "error")
            self._status_from_config()
            return
        self._append_log("[登录成功，Cookie 已自动保存]")
        self.toast("登录成功，已自动获取 Cookie", "success")
        self._check_login()

    def _on_login_fail(self, msg):
        if self._closing:
            return
        self._logging_in = False
        self._login_cancel = False
        self._set_login_ui(False)
        self._append_log(f"[登录失败] {msg}")
        if msg != "已取消登录":
            short = msg if len(msg) <= 22 else "登录失败，请重试或粘贴 Cookie"
            self.toast(short, "error")
        self._status_from_config()

    # ---------- 下载 ----------
    def _toggle_start(self):
        if self._busy:
            if self.eng.pause:
                self.eng.pause = False
                self._set_running_state()
                self._append_log("[继续]")
            else:
                self.eng.pause = True
                self._set_paused_state()
                self._append_log("[已暂停]")
            return

        sel = [(r.cid, self._course_dir(r)) for r in self._rows if r.is_checked()]
        if not sel:
            self.toast("请先勾选要下载的课程", "error")
            return

        self._busy = True
        self.eng.stop = False
        self.eng.pause = False
        self.eng._ck.clear()
        self._append_log("=== 开始 ===")
        self._bar.set_value(0, 1, animate=False)
        self._prog_status.setText("准备中…")
        self._prog_meta.setText("")
        self._set_running_state()
        threading.Thread(target=self._download_worker, args=(sel,), daemon=True).start()

    def _download_worker(self, sel):
        try:
            for c, course_dir in sel:
                if self.eng.stop:
                    break
                self.log_sig.emit(f"--- 课堂 {c} ---")
                self.eng.run(c, course_dir, self._prog_cb, self._log_cb)
        except Exception as e:
            self.log_sig.emit(f"[错误] {e}")
        self.done_sig.emit()

    def _log_cb(self, msg):
        if msg:
            self.log_sig.emit(str(msg))

    def _prog_cb(self, cur, tot, stat=""):
        self.prog_sig.emit(int(cur), int(tot), str(stat))

    def _on_prog(self, cur, tot, stat):
        self._bar.set_value(cur, tot)
        p = int(cur / tot * 100) if tot else 0
        self._prog_meta.setText(f"{cur} / {tot} · {p}%")
        self._prog_status.setText(stat if stat else "正在下载…")

    def _stop(self):
        self.eng.stop = True
        self.eng.pause = False
        self._append_log("[已停止]")
        self._prog_status.setText("正在停止…")
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)

    def _on_done(self):
        if self._closing:
            return
        self._busy = False
        stopped = self.eng.stop
        self._set_idle_state()
        if stopped:
            self._prog_status.setText("已停止")
        else:
            self._append_log("=== 完成 ===")
            self._prog_status.setText("全部完成")
            self.toast("所有课件已下载完毕！", "success")

    def _set_running_state(self):
        self._start_btn.setText("暂停")
        self._start_btn.setIcon("pause")
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
        self._refresh_btn.setEnabled(False)
        self._all_btn.setEnabled(False)
        self._one_btn.setEnabled(False)
        self._paste_btn.setEnabled(False)
        self._prog_status.setText("正在下载…")

    def _set_paused_state(self):
        self._start_btn.setText("继续")
        self._start_btn.setIcon("play")
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
        self._one_btn.setEnabled(False)
        self._paste_btn.setEnabled(False)
        self._prog_status.setText("已暂停")

    def _set_idle_state(self):
        self._start_btn.setText("开始下载")
        self._start_btn.setIcon("download")
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._refresh_btn.setEnabled(True)
        self._all_btn.setEnabled(True)
        self._apply_login_buttons()

    # ---------- 日志 / 提示 ----------
    def _append_log(self, msg):
        if not msg:
            return
        self._log_view.appendPlainText(msg)
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def toast(self, text, kind="info"):
        if self._toast is not None:
            self._toast.deleteLater()
            self._toast = None
        t = self.t
        bg, fg = {
            "success": (t.success, "#FFFFFF"),
            "error": (t.danger, "#FFFFFF"),
            "info": (t.tooltip_bg, t.tooltip_text),
        }.get(kind, (t.tooltip_bg, t.tooltip_text))
        lab = QLabel(text, self._surface)
        lab.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        lab.setStyleSheet(
            f"background: {bg}; color: {fg}; border-radius: 2px; padding: 10px 18px; font-size: 11px;")
        lab.adjustSize()
        x = (self._surface.width() - lab.width()) // 2
        y = self._surface.height() - lab.height() - 24
        lab.move(x, y)
        lab.show()
        lab.raise_()
        self._toast = lab
        eff = QGraphicsOpacityEffect(lab)
        eff.setOpacity(0.0)
        lab.setGraphicsEffect(eff)
        a = QPropertyAnimation(eff, b"opacity", lab)
        a.setDuration(160)
        a.setStartValue(0.0)
        a.setEndValue(1.0)
        a.setEasingCurve(QEasingCurve.OutCubic)
        a.start()
        QTimer.singleShot(2600, lambda: self._hide_toast(lab))

    def _hide_toast(self, lab):
        if lab is not self._toast:
            return
        self._toast = None
        eff = lab.graphicsEffect()
        if eff is None:
            lab.deleteLater()
            return
        a = QPropertyAnimation(eff, b"opacity", lab)
        a.setDuration(240)
        a.setStartValue(1.0)
        a.setEndValue(0.0)
        a.start()
        a.finished.connect(lab.deleteLater)

    def showEvent(self, e):
        super().showEvent(e)
        if getattr(self, "_first_show", True):
            self._first_show = False
            QTimer.singleShot(0, lambda: self.apply_theme(self._dark, persist=False, animate=False))

    def closeEvent(self, e):
        self._closing = True
        self.eng.stop = True
        if self._logging_in:
            self._login_cancel = True
            if self._login_proc is not None:
                try:
                    self._login_proc.terminate()
                except Exception:
                    pass
        super().closeEvent(e)


# ============================ 入口 ============================

def main():
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PanSomeone.ChangJiangPPT")
        except Exception:
            pass
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setApplicationName("长江雨课堂PPT批量下载器")
    f = QFont("Microsoft YaHei UI")
    f.setPointSize(9)
    app.setFont(f)

    win = MainWindow()
    win.show()
    QTimer.singleShot(150, win.startup)
    sys.exit(app.exec_())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        tb = traceback.format_exc()
        try:
            (DATA_DIR / "error.log").write_text(tb, encoding="utf-8")
        except Exception:
            pass
        try:
            _app = QApplication.instance() or QApplication(sys.argv)
            QMessageBox.critical(None, "启动失败", tb[-1600:])
        except Exception:
            pass

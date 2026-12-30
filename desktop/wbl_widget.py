#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""万宝楼关注监控 · 桌面置顶小组件（Windows）

运行后会：
  - 在桌面右下角显示一个无边框置顶的倒计时小组件（可拖动、可置顶开关、可收进托盘）
  - 同时启动本地桥服务（默认端口 17873），接收浏览器油猴脚本的数据
  - 到达提醒节点时响铃并让小窗抖动（不拉起/不改变主界面状态）；登录失效、脚本断开时红条警示
  - 手机可与电脑连同一 Wi-Fi 后打开底部显示的「手机看板」地址

用法：  py wbl_widget.py
"""
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox

import bridge_server as bs

try:
    import winsound
except Exception:  # 非 Windows 下静音运行
    winsound = None

BG = "#12151c"
CARD = "#1a202c"
CARD_URGENT = "#3d1a1d"
CARD_SOON = "#2b2617"
LINE = "#242c3a"
TXT = "#e8eef7"
MUTED = "#8b96a8"
GREEN = "#2ecc71"
YELLOW = "#f1c40f"
ORANGE = "#ff8c1a"
RED = "#ff4d4f"
GRAY = "#778394"
ACCENT = "#19b5c9"
HOVER_BG = "#22344a"
ACCENT_FG = "#0b1118"
TIP_BG = "#1e2634"
HOVER_DIM_BG = "#1d2939"
NAME_HOVER_FG = "#ffffff"
DIM_HOVER_FG = "#c3cddd"
SCROLL_THUMB = "#3b4a5f"
SCROLL_THUMB_ACTIVE = "#5b6f88"

THEMES = {
    "night": {
        "BG": "#12151c", "CARD": "#1a202c", "CARD_URGENT": "#3d1a1d", "CARD_SOON": "#2b2617",
        "LINE": "#242c3a", "TXT": "#e8eef7", "MUTED": "#8b96a8",
        "GREEN": "#2ecc71", "YELLOW": "#f1c40f", "ORANGE": "#ff8c1a", "RED": "#ff4d4f",
        "GRAY": "#778394", "ACCENT": "#19b5c9", "HOVER_BG": "#22344a",
        "ACCENT_FG": "#0b1118", "TIP_BG": "#1e2634", "HOVER_DIM_BG": "#1d2939",
        "NAME_HOVER_FG": "#ffffff", "DIM_HOVER_FG": "#c3cddd",
        "SCROLL_THUMB": "#3b4a5f", "SCROLL_THUMB_ACTIVE": "#5b6f88",
    },
    "day": {
        "BG": "#eef2f6", "CARD": "#ffffff", "CARD_URGENT": "#ffe1df", "CARD_SOON": "#fff3cc",
        "LINE": "#d4dde6", "TXT": "#1e2b38", "MUTED": "#56697b",
        "GREEN": "#137a47", "YELLOW": "#8b6b00", "ORANGE": "#b45309", "RED": "#d93a3a",
        "GRAY": "#647789", "ACCENT": "#1f6fb8", "HOVER_BG": "#dcebfa",
        "ACCENT_FG": "#ffffff", "TIP_BG": "#2a3644", "HOVER_DIM_BG": "#e4eaf0",
        "NAME_HOVER_FG": "#0d2a45", "DIM_HOVER_FG": "#3b4a59",
        "SCROLL_THUMB": "#aebdcc", "SCROLL_THUMB_ACTIVE": "#7f93a6",
    },
}
THEME_NAMES = [("night", "夜间"), ("day", "日间")]


def apply_theme(name):
    """按配置切换整窗配色（通过更新模块级颜色常量，重启界面后全部生效）"""
    p = THEMES.get(name) or THEMES["night"]
    globals().update(p)


def norm_theme(name):
    return name if name in THEMES else "night"
FONT_CN = "Microsoft YaHei UI"
MIN_W = 330   # 窗口最小宽度，防止缩得过窄显示不全
MIN_H = 240   # 窗口最小高度
MINI_BIG_SCALE = 5.0       # 剩余 5 分钟内迷你倒计时放大的倍数（约 4-6 倍）
MINI_BIG_MS = 5 * 60 * 1000
MINI_SHAKE_STEP_MS = 40    # 迷你窗抖动每帧间隔（毫秒）
MINI_SHAKE_DURATION_MS = 1800  # 迷你窗单次抖动总时长（毫秒）
FONT_LEVELS = {"small": 0.86, "normal": 1.0, "large": 1.16, "xlarge": 1.34}
FONT_LEVEL_NAMES = [("small", "小"), ("normal", "标准"), ("large", "大"), ("xlarge", "特大")]

# 单实例：同一 Windows 登录会话只允许运行一个小组件（含 VBS 多次双击）
_SINGLE_INSTANCE_MUTEX_NAME = "Local\\WBLMonitorWidget_SingleInstance_v1"
_SINGLE_INSTANCE_HANDLE = None


def _acquire_single_instance():
    """用 Windows 命名互斥量保证单实例；获取失败（已有实例）返回 False。"""
    global _SINGLE_INSTANCE_HANDLE
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_bool
        handle = k32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX_NAME)
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _SINGLE_INSTANCE_HANDLE = handle
        return True
    except Exception:
        # 获取互斥量失败时不阻塞启动，端口占用检查仍会作为兜底
        return True


def _release_single_instance():
    global _SINGLE_INSTANCE_HANDLE
    handle = _SINGLE_INSTANCE_HANDLE
    _SINGLE_INSTANCE_HANDLE = None
    if os.name != "nt" or not handle:
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_bool
        k32.CloseHandle(handle)
    except Exception:
        pass


def mini_short_name(name, limit=10):
    """迷你小窗标题：压缩空白，超过指定字数用省略号截断。"""
    s = " ".join(str(name or "").split())
    if not s:
        return ""
    if len(s) <= limit:
        return s
    return s[:max(1, limit - 1)] + "…"


def asset_path(name):
    """程序图标等随包资源：脚本同目录存在则返回路径，否则返回空串。"""
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
        return p if os.path.isfile(p) else ""
    except Exception:
        return ""


def fmt_cd(remain_ms):
    if remain_ms is None:
        return "--:--:--"
    if remain_ms <= 0:
        return "开抢!"
    s = int(remain_ms // 1000)
    h, m, ss = s // 3600, s % 3600 // 60, s % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{ss:02d}"
    return f"{m:02d}:{ss:02d}"


def fmt_clock(deadline_ms, now_ms=None):
    """把开抢时间戳转成现实时间文案：今天 HH:MM:SS / 明天 HH:MM:SS / MM-DD HH:MM"""
    if not deadline_ms:
        return ""
    try:
        d = time.localtime(deadline_ms / 1000.0)
        n = time.localtime((now_ms if now_ms else time.time() * 1000) / 1000.0)
        if (d.tm_year, d.tm_yday) == (n.tm_year, n.tm_yday):
            return time.strftime("%H:%M:%S", d)
        nd = time.localtime(((now_ms if now_ms else time.time() * 1000) + 86400000) / 1000.0)
        if (d.tm_year, d.tm_yday) == (nd.tm_year, nd.tm_yday):
            return "明天 " + time.strftime("%H:%M:%S", d)
        return time.strftime("%m-%d %H:%M", d)
    except Exception:
        return ""


def meta_text(parts):
    """把商品元信息拼成一行：用留白分组，避免密集的中点串。"""
    vals = [str(p) for p in parts if p not in (None, "")]
    return "  ".join(vals) if vals else " "


class Sound:
    """后台线程串行播放提示音，避免卡住界面"""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.q = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def play(self, kind):
        if self.enabled and winsound:
            self.q.put(kind)

    def _run(self):
        while True:
            kind = self.q.get()
            try:
                if kind == "start":
                    seq = [(1250, 130), (0, 50)] * 6
                elif kind == "urgent":
                    seq = [(1100, 100), (0, 60), (1100, 100), (0, 60), (1100, 150)]
                elif kind == "warn":
                    seq = [(920, 130), (0, 80), (920, 130)]
                elif kind == "error":
                    seq = [(500, 200), (0, 80), (400, 260)]
                else:
                    seq = [(880, 110)]
                for f, d in seq:
                    if f == 0:
                        time.sleep(d / 1000.0)
                    else:
                        winsound.Beep(f, d)
            except Exception:
                time.sleep(0.1)


_last_open_attempt = 0.0
_last_focused_target = None  # 最近一次 focus_edge 选中的浏览器窗口 (hwnd,title,cls,pid,iconic)
_bg_fg_cache = 0
_last_browser_hwnd = 0
_last_browser_seen = 0.0
_proc_name_cache = {}  # pid -> (进程名, 查询时间)
_proc_exe_cache = {}   # pid -> (可执行文件完整路径, 查询时间)
TYPE_TAB = {2: "role", 3: "skin", 4: "blueprint"}

_BROWSER_EXE_NAMES = {
    "chrome.exe", "msedge.exe", "firefox.exe", "chromium.exe", "brave.exe", "opera.exe",
    "vivaldi.exe", "iexplore.exe", "360se.exe", "360chrome.exe", "360chromex.exe", "360browser.exe",
    "sogouexplorer.exe", "qqbrowser.exe", "qqbrowserx.exe", "quark.exe", "quarkbrowser.exe",
    "ucbrowser.exe", "maxthon.exe", "theworld.exe", "baidubrowser.exe", "liebao.exe",
    "2345explorer.exe", "115browser.exe", "tabbit.exe", "tabbit browser.exe", "yewen.exe", "pagewen.exe",
    "arc.exe", "waterfox.exe", "librewolf.exe", "floorp.exe", "palemoon.exe", "zen.exe",
}


def _process_name_for_pid(pid):
    """取进程可执行文件名（小写），用于区分真正浏览器和同样使用 Chrome_WidgetWin 的 Electron 应用。"""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return ""
    if pid <= 0:
        return ""
    cached = _proc_name_cache.get(pid)
    if cached and time.time() - cached[1] < 30:
        return cached[0]
    name = ""
    handle = None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)
        ]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_bool
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(size)):
                name = os.path.basename(buf.value or "").lower()
    except Exception:
        name = ""
    finally:
        try:
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass
    if len(_proc_name_cache) > 256:
        _proc_name_cache.clear()
    _proc_name_cache[pid] = (name, time.time())
    return name


def _process_exe_path(pid):
    """取进程可执行文件完整路径，用于在同一个浏览器里打开新标签页。"""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return ""
    if pid <= 0:
        return ""
    cached = _proc_exe_cache.get(pid)
    if cached and time.time() - cached[1] < 30:
        return cached[0]
    path = ""
    handle = None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)
        ]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_bool
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(size)):
                path = buf.value or ""
    except Exception:
        path = ""
    finally:
        try:
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass
    if len(_proc_exe_cache) > 256:
        _proc_exe_cache.clear()
    _proc_exe_cache[pid] = (path, time.time())
    return path


def _win_user32():
    user32 = ctypes.windll.user32
    try:
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_bool
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = ctypes.c_bool
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_bool
        user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
        user32.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool]
        user32.AttachThreadInput.restype = ctypes.c_bool
    except Exception:
        pass
    return user32


def _window_meta(user32, hwnd):
    pid = ctypes.c_ulong(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    title = ""
    try:
        n = user32.GetWindowTextLengthW(hwnd)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, ctypes.cast(buf, ctypes.c_void_p), n + 1)
            title = buf.value or ""
    except Exception:
        pass
    cls = ""
    try:
        cbuf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, ctypes.cast(cbuf, ctypes.c_void_p), 256)
        cls = cbuf.value or ""
    except Exception:
        pass
    return int(pid.value), title, cls


def _is_browser_window(title, cls, pid=None):
    title = title or ""
    cls = cls or ""
    if cls.startswith("Tk"):
        return False  # 排除本工具自己的 tkinter 窗口
    proc = _process_name_for_pid(pid) if pid else ""
    if proc:
        if proc in _BROWSER_EXE_NAMES:
            return True
        if "browser" in proc or "tabbit" in proc or "yewen" in proc or "pagewen" in proc:
            return True
        # 已知是其它桌面程序（VS Code / 微信 / Slack / QQ / Thunderbird / 资源管理器等）时，
        # 即使标题含「万宝楼」或窗口类同样是 Chrome_WidgetWin/MozillaWindowClass，也不能当成浏览器。
        return False
    # 进程名拿不到时才退回按标题关键词识别（不再仅凭窗口类判断）
    if "万宝楼" in title:
        return True
    marks = ("Edge", "edge", "Chrome", "chrome", "Firefox", "firefox",
             "浏览器", "页问", "Tabbit", "tabbit", "夸克", "搜狗", "360安全", "360极速")
    return any(m in title for m in marks)


def _diag_source_none(diag):
    """只有真正“接口失败且 DOM 也没读到商品”的 source=none 才提示；DOM 兜底正常时不误报。"""
    if not isinstance(diag, dict):
        return False
    if diag.get("stale"):
        return False
    src = diag.get("source")
    if src is not None:
        return src == "none"
    # 兼容旧版油猴快照没有 diag.source 的情况
    try:
        dom_count = int(diag.get("domCount") or 0)
    except (TypeError, ValueError):
        dom_count = 0
    return diag.get("hasApiData") is False and dom_count <= 0


def _version_tuple(v):
    try:
        parts = [int(x) for x in str(v or "").strip().split(".")[:3]]
    except (TypeError, ValueError):
        return None
    if not parts:
        return None
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _userscript_outdated(script_version, min_version=None):
    """旧版油猴脚本没有版本字段或版本低于最低要求时返回 True。"""
    cur = _version_tuple(script_version)
    need = _version_tuple(min_version or getattr(bs, "MIN_USCRIPT_VERSION", ""))
    if cur is None:
        return True
    if need is None:
        return False
    return cur < need


def remember_foreground_browser():
    """记录用户刚才正在用的浏览器窗口，避免万宝楼在后台标签时找不到原窗口而新开页面"""
    global _bg_fg_cache, _last_browser_hwnd, _last_browser_seen
    try:
        user32 = _win_user32()
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return
        if hwnd == _bg_fg_cache:
            if hwnd == _last_browser_hwnd:
                _last_browser_seen = time.time()
            return
        _bg_fg_cache = hwnd
        pid, title, cls = _window_meta(user32, hwnd)
        if pid == os.getpid():
            return
        if _is_browser_window(title, cls, pid):
            _last_browser_hwnd = hwnd
            _last_browser_seen = time.time()
    except Exception:
        pass


def _list_browser_windows(user32):
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, lparam):
        try:
            h = int(hwnd or 0)
            if not h or not user32.IsWindowVisible(h):
                return True
            pid, title, cls = _window_meta(user32, h)
            if pid == os.getpid():
                return True
            if not title or not _is_browser_window(title, cls, pid):
                return True
            out.append((h, title, cls, pid, bool(user32.IsIconic(h))))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_enum, 0)
    except Exception:
        pass
    return out


def _activate_window(user32, hwnd):
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = int(user32.GetForegroundWindow() or 0)
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = 0
        if fg:
            fg_pid = ctypes.c_ulong(0)
            fg_tid = int(user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid)))
        attached = False
        if fg_tid and cur_tid != fg_tid:
            try:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            except Exception:
                attached = False
        try:
            # 模拟按一下 Alt 以绕过前台窗口锁定
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                try:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
                except Exception:
                    pass
        return True
    except Exception:
        return False


def _choose_browser_window(user32):
    """按之前规则选出要聚焦的浏览器窗口元组 (hwnd,title,cls,pid,iconic)。"""
    wins = _list_browser_windows(user32)
    target = None
    wbl = [w for w in wins if "万宝楼" in w[1]]
    recent_pref = bool(_last_browser_hwnd and time.time() - _last_browser_seen < 600)
    # 有万宝楼窗口时，只允许“上次浏览器”在万宝楼窗口里优先；不能拿普通 Chrome 盖过万宝楼窗口。
    # 没有万宝楼标题窗口时（如万宝楼标签在后台、标题不含“万宝楼”），才允许回退到上次浏览器。
    pref_wbl = next((w for w in wbl if w[0] == _last_browser_hwnd), None) if recent_pref else None
    pref_any = next((w for w in wins if w[0] == _last_browser_hwnd), None) if recent_pref else None
    if pref_wbl and (not pref_wbl[4] or len(wbl) <= 1):
        target = pref_wbl
    elif wbl:
        # EnumWindows 按 Z 序返回，优先未最小化的窗口
        wbl.sort(key=lambda w: 1 if w[4] else 0)
        target = wbl[0]
    elif pref_any:
        target = pref_any
    elif wins:
        normal = [w for w in wins if not w[4]]
        target = (normal or wins)[0]
    return target


def focus_edge(focus=None):
    """把已打开的万宝楼浏览器窗口（兼容 Edge/Chrome/页问等）提到最前；只有完全找不到浏览器窗口才新开"""
    global _last_open_attempt, _last_focused_target
    _last_focused_target = None
    try:
        user32 = _win_user32()
        target = _choose_browser_window(user32)
        if target:
            _activate_window(user32, target[0])
            _last_focused_target = target
            return True
    except Exception:
        pass
    # 兜底：完全没找到浏览器窗口才用默认浏览器新开；3 秒内不重复，避免连点刷出多个标签
    if time.time() - _last_open_attempt < 3.0:
        return False
    _last_open_attempt = time.time()
    try:
        webbrowser.open(follow_focus_url(focus) if focus else "https://jx3.seasunwbl.com/follow?t=skin")
    except Exception:
        pass
    return False


def follow_focus_url(focus):
    """构造关注页高亮地址：带上类型分组和 wbl_focus_ts，油猴允许新标签处理这条打开前的旧指令。"""
    focus = focus or {}
    try:
        tp = int(focus.get("type"))
    except (TypeError, ValueError):
        tp = None
    tab = TYPE_TAB.get(tp, "skin")
    ts = int(focus.get("ts") or 0)
    url = f"https://jx3.seasunwbl.com/follow?t={tab}"
    if ts:
        url += f"&wbl_focus_ts={ts}"
    return url


def _open_url_in_browser(target, url):
    """优先用已打开浏览器自己的 exe 打开新标签（同窗口/同配置），拿不到再退回默认浏览器。"""
    try:
        if target and len(target) >= 4 and target[3]:
            exe = _process_exe_path(target[3])
            if exe and os.path.exists(exe):
                subprocess.Popen([exe, url], close_fds=True)
                return True
    except Exception:
        pass
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


class SlimScrollbar(tk.Canvas):
    """自绘 6px 细滚动条：系统原生滚动条在浅色主题下是一条灰块、看不见滑块位置，这里统一主题配色。"""

    def __init__(self, parent, command, width=6, **kw):
        super().__init__(parent, width=width, bg=BG, highlightthickness=0, bd=0, **kw)
        self.command = command
        self._first = 0.0
        self._last = 1.0
        self._drag = None
        self._hover = False
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def set(self, first, last):
        try:
            self._first = max(0.0, min(1.0, float(first)))
            self._last = max(self._first, min(1.0, float(last)))
        except (TypeError, ValueError):
            self._first, self._last = 0.0, 1.0
        self._draw()

    def _geom(self):
        h = max(1, int(self.winfo_height()))
        w = max(1, int(self.winfo_width()))
        return h, w

    def _thumb_span(self):
        h, _w = self._geom()
        pad = 1.0
        usable = max(1.0, h - 2 * pad)
        span = max(0.0, self._last - self._first)
        y0 = pad + self._first * usable
        y1 = pad + self._last * usable
        min_len = min(usable, 18.0)
        if y1 - y0 < min_len:
            mid = (y0 + y1) / 2.0
            y0 = mid - min_len / 2.0
            y1 = mid + min_len / 2.0
            if y0 < pad:
                y0, y1 = pad, pad + min_len
            if y1 > pad + usable:
                y0, y1 = pad + usable - min_len, pad + usable
        return y0, y1, span

    def _draw(self):
        try:
            self.delete("all")
            if self._last - self._first >= 0.999:
                return
            h, w = self._geom()
            y0, y1, _span = self._thumb_span()
            color = SCROLL_THUMB_ACTIVE if (self._hover or self._drag is not None) else SCROLL_THUMB
            cx = w / 2.0
            lw = max(3, min(5, w - 2))
            # 用圆头线段画胶囊滑块，比矩形更轻，不抢列表内容
            self.create_line(cx, y0 + lw / 2.0, cx, y1 - lw / 2.0, fill=color, width=lw, capstyle="round")
        except Exception:
            pass

    def _on_press(self, e):
        try:
            y0, y1, span = self._thumb_span()
            h, _w = self._geom()
            pad = 1.0
            usable = max(1.0, h - 2 * pad)
            if span >= 0.999:
                return "break"
            if y0 <= e.y <= y1:
                self._drag = ("thumb", e.y, self._first)
            else:
                # 点击空白轨道：把滑块中心移到点击位置，并直接进入拖动
                target = max(0.0, min(1.0 - span, (e.y - pad) / usable - span / 2.0))
                self.command("moveto", target)
                self._drag = ("thumb", e.y, target)
            self._draw()
        except Exception:
            pass
        return "break"

    def _on_drag(self, e):
        try:
            if not self._drag:
                return "break"
            _mode, start_y, start_first = self._drag
            h, _w = self._geom()
            usable = max(1.0, h - 2.0)
            span = max(0.0, self._last - self._first)
            delta = (e.y - start_y) / usable
            target = max(0.0, min(1.0 - span, start_first + delta))
            self.command("moveto", target)
        except Exception:
            pass
        return "break"

    def _on_release(self, _e):
        self._drag = None
        self._draw()
        return "break"

    def _on_enter(self, _e):
        self._hover = True
        self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._draw()


class Row:
    def __init__(self, parent, app, item_id, dim=False):
        self.app = app
        self.id = item_id
        self.dim = dim
        self.hover = False
        self.base_bg = CARD
        self.name_fg_base = MUTED if dim else TXT
        self.frame = tk.Frame(parent, bg=CARD, highlightthickness=2, highlightbackground=CARD)
        self.inner = tk.Frame(self.frame, bg=CARD)
        # 两列两行的网格：左列商品名/副标题，右列倒计时/开抢时间。
        # 同一行的左右控件在各自行高内垂直居中，保证标题与倒计时、副标题与时间基线对齐，
        # 不再因为 17 号倒计时行高比 10 号标题更高而把右侧第二行整体压低。
        self.inner.pack(fill="x", padx=6, pady=(2, 6))
        self.inner.grid_columnconfigure(0, weight=1)
        self.inner.grid_columnconfigure(1, weight=0)
        self.name_row = tk.Frame(self.inner, bg=CARD)
        self.name_row.grid(row=0, column=0, sticky="ew")
        self.new_badge = tk.Label(self.name_row, text="NEW", bg=CARD, fg=ORANGE,
                                  font=app.fnt(FONT_CN, 9, "bold"), padx=4, pady=0, bd=0)
        self.name = tk.Label(self.name_row, text="", font=app.fnt(FONT_CN, 9 if dim else 10, "bold"),
                             fg=self.name_fg_base, bg=CARD, anchor="w", bd=0, padx=0, pady=1)
        self.name.pack(side="left", fill="x", expand=True)
        self.sub = tk.Label(self.inner, text="", font=app.fnt(FONT_CN, 9), fg=MUTED, bg=CARD, anchor="w",
                            justify="left", bd=0, padx=0, pady=1)
        self.sub.grid(row=1, column=0, sticky="ew")
        # 兼容既有引用：left 即左列标题行，宽度与左列可用宽度一致
        self.left = self.name_row
        self._full_name = ""
        self._full_sub = ""
        self._name_font_spec = None
        self._name_font = None
        self._sub_font_spec = None
        self._sub_font = None
        self._col_w = 0
        self.left.bind("<Configure>", self._on_left_configure, add="+")
        self.cd = tk.Label(self.inner, text="", font=app.fnt(FONT_CN, 10, "bold") if dim else app.fnt("Consolas", 17, "bold"),
                           fg=GRAY if dim else TXT, bg=CARD, anchor="e", bd=0, padx=0, pady=1)
        self.cd.grid(row=0, column=1, sticky="e", padx=(4, 0))
        self.st = tk.Label(self.inner, text="", font=app.fnt(FONT_CN, 9), fg=MUTED, bg=CARD, anchor="e",
                           bd=0, padx=0, pady=1)
        self.st.grid(row=1, column=1, sticky="e", padx=(4, 0))
        self._widgets = (self.frame, self.inner, self.left, self.name_row, self.new_badge, self.name, self.sub, self.cd, self.st)
        for w in self._widgets:
            try:
                w.configure(cursor="hand2")
            except Exception:
                pass
            w.bind("<Button-1>", self._click)
            w.bind("<Button-3>", self._right_click)
            w.bind("<Enter>", self._hover_schedule)
            w.bind("<Leave>", self._hover_schedule)

    def _on_left_configure(self, e):
        try:
            w = max(1, int(e.width))
            if w != self._col_w:
                self._col_w = w
                self._fit_name()
                self._fit_sub()
        except Exception:
            pass

    def _measure_name_font(self):
        spec = self.name.cget("font")
        if self._name_font_spec != spec or self._name_font is None:
            self._name_font_spec = spec
            self._name_font = tkfont.Font(font=spec)
        return self._name_font

    def _measure_sub_font(self):
        spec = self.sub.cget("font")
        if self._sub_font_spec != spec or self._sub_font is None:
            self._sub_font_spec = spec
            self._sub_font = tkfont.Font(font=spec)
        return self._sub_font

    @staticmethod
    def _ellipsize(f, full, avail):
        if avail <= 4:
            return full
        avail = max(16, avail)
        if f.measure(full) <= avail:
            return full
        ell = "…"
        lo, hi = 0, len(full)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.measure(full[:mid] + ell) <= avail:
                lo = mid
            else:
                hi = mid - 1
        return (full[:lo] + ell) if lo > 0 else ell

    def _col_avail(self):
        w = self._col_w
        if w <= 4:
            try:
                w = int(self.left.winfo_width())
            except Exception:
                w = 0
        return max(0, w - 1)

    def _fit_name(self):
        """按当前实际可用宽度做省略号截断，避免长商品名被直接裁掉。"""
        if not self._full_name:
            return
        try:
            avail = self._col_avail()
            if avail > 4:
                try:
                    if self.new_badge.winfo_manager():
                        avail -= self.new_badge.winfo_reqwidth() + 5
                except Exception:
                    pass
                text = self._ellipsize(self._measure_name_font(), self._full_name, avail)
            else:
                text = self._full_name
            if self.name.cget("text") != text:
                self.name.configure(text=text)
        except Exception:
            pass

    def _fit_sub(self):
        """副标题固定单行，超宽时省略号截断，不换行撑高行高或顶到右侧倒计时。"""
        if not self._full_sub:
            if self.sub.cget("text"):
                self.sub.configure(text="")
            return
        try:
            text = self._ellipsize(self._measure_sub_font(), self._full_sub, self._col_avail())
            if self.sub.cget("text") != text:
                self.sub.configure(text=text)
        except Exception:
            pass

    def set_name(self, name):
        self._full_name = str(name or "")
        self._fit_name()

    def set_sub(self, text):
        self._full_sub = str(text or "")
        self._fit_sub()

    def _click(self, _e=None):
        self.app.focus_item(self.id)

    def _right_click(self, _e=None):
        try:
            self.app.open_item_mini(self.id)
        except Exception as ex:
            try:
                bs.log(f"右键创建商品倒计时小窗失败: {ex}")
            except Exception:
                pass
        return "break"

    def _hover_schedule(self, _e=None):
        try:
            self.app.root.after(12, self._check_hover)
        except Exception:
            pass

    def _check_hover(self):
        try:
            if not self.frame.winfo_exists():
                return
            px, py = self.app.root.winfo_pointerxy()
            x, y = self.frame.winfo_rootx(), self.frame.winfo_rooty()
            w, h = self.frame.winfo_width(), self.frame.winfo_height()
            inside = (x <= px < x + w) and (y <= py < y + h)
            if inside != self.hover:
                self.hover = inside
                self._apply_colors()
        except Exception:
            pass

    def _apply_colors(self):
        if self.hover:
            bg = (HOVER_DIM_BG if self.dim else HOVER_BG)
            border = ACCENT
            name_fg = (DIM_HOVER_FG if self.dim else NAME_HOVER_FG)
        else:
            bg = self.base_bg
            border = self.base_bg
            name_fg = self.name_fg_base
        for w in self._widgets:
            try:
                if w is self.frame:
                    w.configure(bg=bg, highlightbackground=border, highlightcolor=border)
                else:
                    w.configure(bg=bg)
            except Exception:
                pass
        try:
            self.name.configure(fg=name_fg)
        except Exception:
            pass

    def set_bg(self, color):
        self.base_bg = color
        self._apply_colors()


def get_virtual_screen_bounds(root=None):
    """返回 Windows 所有显示器拼成的虚拟桌面范围 (left, top, right, bottom)。

    多显示器时左侧/上方屏幕的坐标可能为负数，不能再用 winfo_screenwidth()
    只按主屏范围裁剪，否则迷你窗拖到副屏松手后会被弹回主屏。
    """
    try:
        user32 = ctypes.windll.user32
        left = int(user32.GetSystemMetrics(76))    # SM_XVIRTUALSCREEN
        top = int(user32.GetSystemMetrics(77))     # SM_YVIRTUALSCREEN
        width = int(user32.GetSystemMetrics(78))   # SM_CXVIRTUALSCREEN
        height = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if width > 0 and height > 0:
            return left, top, left + width, top + height
    except Exception:
        pass
    if root is not None:
        try:
            return 0, 0, int(root.winfo_screenwidth()), int(root.winfo_screenheight())
        except Exception:
            pass
    return 0, 0, 1920, 1080


class MiniWin:
    """单个迷你倒计时小窗：默认「最近开抢」或某个指定商品各用一个实例"""

    def __init__(self, app, key, pos_x, pos_y):
        self.app = app
        self.key = key
        self.top = tk.Toplevel(app.root)
        self.top.overrideredirect(True)
        self.top.configure(bg=BG)
        try:
            self.top.attributes("-topmost", bool(app.cfg.get("widget", {}).get("always_on_top", True)))
            self.top.attributes("-alpha", 0.94)
        except Exception:
            pass
        self.frame = tk.Frame(self.top, bg=BG, highlightbackground=LINE, highlightthickness=1)
        self.frame.pack(fill="both", expand=True)
        self.product_name = ""
        self._name_text = ""
        self._name_shown = False
        # 多个悬浮球同时存在时才显示商品名；只有一个球时只显示倒计时
        self.name_lbl = tk.Label(self.frame, text="", fg=ACCENT, bg=BG,
                                 font=(FONT_CN, 9), padx=10, pady=0,
                                 anchor="center", cursor="hand2")
        self.lbl = tk.Label(self.frame, text="--:--:--", fg=TXT, bg=BG,
                            font=("Consolas", 22, "bold"), padx=14, pady=5, cursor="hand2")
        self.lbl.pack()
        self.pos_x, self.pos_y = int(pos_x), int(pos_y)
        self.drag = None
        self.moved = False
        self.was_shaking = False
        self._press_x = 0
        self._press_y = 0
        self.big = False
        self.shaking = False
        self.shake_pending = 0
        self.shake_serial = 0
        self.shake_dx = 0
        self.shake_after = None
        self.last_text = ""
        self.cur_w, self.cur_h = 0, 0
        for w in (self.frame, self.name_lbl, self.lbl):
            w.bind("<ButtonPress-1>", self._start)
            w.bind("<B1-Motion>", self._move)
            w.bind("<ButtonRelease-1>", self._release)
            w.bind("<Button-3>", self._popup)
        self.top.update_idletasks()
        self.geometry()

    def _start(self, e):
        # 记录按下时是否正在抖动：抖动中单击只停止该小窗动画，不触发点击跳转/高亮
        self.was_shaking = bool(self.shaking)
        self._press_x = e.x_root
        self._press_y = e.y_root
        self.stop_shake()
        self.drag = (e.x_root - self.pos_x, e.y_root - self.pos_y)
        self.moved = False

    def _move(self, e):
        if not self.drag:
            return
        nx = e.x_root - self.drag[0]
        ny = e.y_root - self.drag[1]
        # 与按下时的起点比较，慢速小幅拖动累计超过阈值也能正确识别为拖动
        if abs(e.x_root - self._press_x) + abs(e.y_root - self._press_y) > 2:
            self.moved = True
        self.pos_x, self.pos_y = nx, ny
        self.top.geometry(f"+{nx}+{ny}")

    def _release(self, _e=None):
        self.drag = None
        if self.moved:
            self.moved = False
            self.was_shaking = False
            self.geometry()
            self.app.on_mini_moved(self)
        elif self.was_shaking:
            self.was_shaking = False
            # 刚才在抖动：只停止抖动，不当成点击
            return
        else:
            self.app.on_mini_clicked(self)

    def _popup(self, e):
        self.app.show_mini_menu(self, e)

    def geometry(self, dx=None, dy=0):
        try:
            w = self.frame.winfo_reqwidth()
            h = self.frame.winfo_reqheight()
            left, top, right, bottom = get_virtual_screen_bounds(self.app.root)
            x = max(left, min(int(self.pos_x), max(left, right - w - 6)))
            y = max(top, min(int(self.pos_y), max(top, bottom - h - 10)))
            if dx is None:
                dx = self.shake_dx if self.shaking else 0
            # 夹回虚拟桌面内后同步回写坐标，避免把屏外坐标保存下来导致下次跳变
            self.pos_x, self.pos_y = x, y
            self.cur_w, self.cur_h = w, h
            # 负坐标必须写成 +-123 形式才是绝对坐标；-123 会被 Tk 当成“距右边 123”
            tx, ty = x + int(dx), y + int(dy)
            self.top.geometry(f"{w}x{h}+{tx}+{ty}")
        except Exception:
            pass

    def is_visible(self):
        try:
            return self.top.winfo_exists() and self.top.state() != "withdrawn"
        except Exception:
            return False

    def apply_scale(self, big):
        try:
            self.big = bool(big)
            scale = MINI_BIG_SCALE if big else 1.0
            self.lbl.configure(
                font=("Consolas", int(round(22 * scale)), "bold"),
                padx=int(round(14 * scale)),
                pady=int(round(5 * scale)),
            )
            self.top.update_idletasks()
            self.frame.update_idletasks()
            self.geometry()
        except Exception as e:
            bs.log(f"迷你倒计时缩放异常: {type(e).__name__}: {e}")

    def set_text(self, text, fg, big):
        self.lbl.configure(text=text, fg=fg)
        if big != self.big:
            # 放大/缩小时保留当前抖动偏移，不打断正在进行的抖动动画
            self.apply_scale(big)
        elif text != self.last_text:
            # 文案长度变化（如 05:00 -> 开抢!）时重新适配窗口宽高
            try:
                self.top.update_idletasks()
                if (self.frame.winfo_reqwidth(), self.frame.winfo_reqheight()) != (self.cur_w, self.cur_h):
                    self.geometry()
            except Exception:
                pass
        self.last_text = text

    def set_name(self, name, show):
        """按需在倒计时上方显示/隐藏商品名，并同步重算窗口几何。"""
        try:
            text = mini_short_name(name)
            show = bool(show and text)
            changed = False
            if text != self._name_text:
                self._name_text = text
                self.name_lbl.configure(text=text)
                changed = True
            if show != self._name_shown:
                self._name_shown = show
                if show:
                    self.name_lbl.pack(side="top", before=self.lbl, pady=(5, 0))
                else:
                    self.name_lbl.pack_forget()
                changed = True
            if changed:
                self.top.update_idletasks()
                self.geometry()
        except Exception as e:
            bs.log(f"迷你倒计时名称刷新异常: {type(e).__name__}: {e}")

    def stop_shake(self):
        self.shake_serial += 1
        if self.shake_after is not None:
            try:
                self.app.root.after_cancel(self.shake_after)
            except Exception:
                pass
            self.shake_after = None
        was = self.shaking or self.shake_dx != 0
        self.shaking = False
        self.shake_pending = 0
        self.shake_dx = 0
        if was:
            self.geometry(0, 0)

    def start_shake(self):
        if not self.is_visible():
            return
        if self.shaking:
            self.shake_pending += 1
            return
        self._run_shake()

    def _run_shake(self):
        """每个 MiniWin 自己维护一套抖动动画（独立回调、独立偏移、独立停止）"""
        self.shake_serial += 1
        serial = self.shake_serial
        self.shaking = True
        step_ms = MINI_SHAKE_STEP_MS
        total_steps = max(12, int(round(MINI_SHAKE_DURATION_MS / float(step_ms))))
        # 小窗按自身宽度取抖动幅度；放大后的 5 倍窗也明显但不至于移出屏幕
        amp = max(20, min(44, int(round((self.cur_w or 114) * 0.06))))
        # 每个小窗起始方向按 key + 触发次数错开，多个小窗同时抖动也各自独立
        seed = sum(ord(c) for c in str(self.key)) + serial
        direction = -1 if seed % 2 else 1
        frames = []
        for i in range(total_steps):
            t = i / float(max(1, total_steps - 1))
            cur_amp = amp * (1.0 - 0.62 * t)
            sign = direction if i % 2 == 0 else -direction
            frames.append(int(round(cur_amp * sign)))
        frames.append(0)

        def step(i):
            if (not self.shaking) or self.shake_serial != serial:
                return
            if i >= len(frames):
                self.shake_after = None
                self.shake_dx = 0
                self.shaking = False
                self.geometry(0, 0)
                if self.shake_pending > 0:
                    self.shake_pending -= 1
                    self._run_shake()
                return
            off = frames[i]
            self.shake_dx = off
            self.geometry(off, 0)
            try:
                self.shake_after = self.app.root.after(step_ms, lambda: step(i + 1))
            except Exception:
                self.shake_after = None
                self.shake_dx = 0
                self.shaking = False
                self.geometry(0, 0)

        step(0)

    def set_topmost(self, on):
        try:
            self.top.attributes("-topmost", bool(on))
        except Exception:
            pass

    def show(self):
        try:
            self.top.deiconify()
            self.top.attributes("-topmost", bool(self.app.cfg.get("widget", {}).get("always_on_top", True)))
            self.geometry()
            self.top.lift()
        except Exception:
            pass

    def hide(self):
        try:
            self.stop_shake()
            self.top.withdraw()
        except Exception:
            pass

    def destroy(self):
        self.stop_shake()
        try:
            self.top.destroy()
        except Exception:
            pass


class WidgetApp:
    def __init__(self, cfg, store, engine, bridge):
        self.cfg = cfg
        self.store = store
        self.engine = engine
        self.bridge = bridge
        self.sound = Sound(bool(cfg.get("sound", True)))
        self.tray_icon = None
        self.hidden = False
        self._order_sig = None
        self.rows = {}
        self._drag = None
        self._resize = None
        self._ping = 0
        self._rz_apply_id = None
        self._font_widgets = []
        self.type_filter = "all"   # "all" 或 2/3/4：主界面当前筛选的监控种类
        self._filter_sig = None
        self._filter_visible = False

        self.root = tk.Tk()
        self.root.title("万宝楼开抢监控")
        self.root.overrideredirect(True)
        self.root.configure(bg=BG)
        self._apply_window_icon()
        wcfg = cfg.get("widget") or {}
        self.width = max(MIN_W, int(wcfg.get("width") or 348))
        mh = wcfg.get("height")
        self.manual_h = int(mh) if mh else None
        self.sold_collapsed = bs._cfg_bool(wcfg.get("sold_collapsed"), False)
        fl = wcfg.get("font_size") or "normal"
        if fl not in FONT_LEVELS:
            fl = "normal"
        self.font_level = fl
        self.font_scale = FONT_LEVELS[fl]
        try:
            self.root.attributes("-alpha", float(wcfg.get("opacity") or 0.96))
        except Exception:
            pass
        self.root.attributes("-topmost", bool(wcfg.get("always_on_top", True)))

        outer = tk.Frame(self.root, bg=BG, highlightbackground=LINE, highlightthickness=1)
        outer.pack(fill="both", expand=True)

        # ---- 标题栏 ----
        head = tk.Frame(outer, bg=BG)
        self._head = head
        head.pack(fill="x", padx=(10, 10), pady=(8, 4))
        # 右侧操作区先固定占位，保证「小窗 / 置顶 / 收起 / 退出」永不被状态文字挤掉；
        # 左侧标题区占用剩余宽度，空间不足时由 _fit_header_status 自动收起状态文字
        #（状态点颜色与警示条仍会提示当前状态）。
        self._head_right = tk.Frame(head, bg=BG)
        self._head_right.pack(side="right", fill="y")
        self._head_left = tk.Frame(head, bg=BG)
        self._head_left.pack(side="left", fill="both", expand=True)

        # 用固定 8px 画布画状态点：比“●”字符更稳，垂直居中不受字体行高影响，
        # 左边缘与卡片/筛选栏/页脚共用同一页面栅格。
        self.dot = tk.Canvas(self._head_left, width=8, height=8, bg=BG, highlightthickness=0, bd=0)
        self._dot_item = self.dot.create_oval(1, 1, 7, 7, fill=GRAY, outline="")
        self.dot.pack(side="left", padx=(0, 3))
        self.title_lbl = tk.Label(self._head_left, text="万宝楼开抢监控", fg=TXT, bg=BG, anchor="w")
        self.regfont(self.title_lbl, FONT_CN, 11, "bold")
        self.title_lbl.pack(side="left")
        self.status_lbl = tk.Label(self._head_left, text="连接中…", fg=MUTED, bg=BG)
        self.regfont(self.status_lbl, FONT_CN, 8)
        self._status_text = "连接中…"
        self._status_fg = MUTED
        self._status_packed = False
        # 从左到右：小窗 置顶 — ✕
        self.mini_show = bs._cfg_bool(wcfg.get("mini_show"), True)
        self.btn_mini = tk.Label(self._head_right, text="小窗", fg=ACCENT if self.mini_show else MUTED, bg=BG, cursor="hand2")
        self.regfont(self.btn_mini, FONT_CN, 8)
        self.btn_mini.pack(side="left", padx=(0, 3))
        self.btn_pin = tk.Label(self._head_right, text="置顶", fg=ACCENT if cfg.get("widget", {}).get("always_on_top", True) else MUTED,
                                bg=BG, cursor="hand2")
        self.regfont(self.btn_pin, FONT_CN, 8)
        self.btn_pin.pack(side="left", padx=(0, 3))
        self.btn_hide = tk.Label(self._head_right, text="—", fg=MUTED, bg=BG, cursor="hand2")
        self.regfont(self.btn_hide, FONT_CN, 10)
        self.btn_hide.pack(side="left", padx=(0, 3))
        self.btn_quit = tk.Label(self._head_right, text="✕", fg=MUTED, bg=BG, cursor="hand2")
        self.regfont(self.btn_quit, FONT_CN, 10)
        # 最右图标与下方卡片文字右边缘对齐（补偿字符右侧留白）
        self.btn_quit.pack(side="left", padx=(0, 3))
        self.btn_quit.bind("<Button-1>", lambda e: self.quit())
        self.btn_hide.bind("<Button-1>", lambda e: self.hide_to_tray())
        self.btn_pin.bind("<Button-1>", lambda e: self.toggle_pin())
        self.btn_mini.bind("<Button-1>", lambda e: self.toggle_mini())
        self._tip_win = None
        for _w, _txt in ((self.btn_mini, "显示 / 隐藏迷你倒计时"),
                         (self.btn_pin, "切换窗口置顶"),
                         (self.btn_hide, "收进系统托盘"),
                         (self.btn_quit, "退出小组件")):
            _w.bind("<Enter>", lambda e, w=_w, t=_txt: self._tip_show(w, t), add="+")
            _w.bind("<Leave>", lambda e: self._tip_hide(), add="+")
            _w.bind("<Button-1>", lambda e: self._tip_hide(), add="+")
        for w in (outer, head, self._head_left, self._head_right, self.dot, self.title_lbl, self.status_lbl):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
        head.bind("<Configure>", lambda e: self._fit_header_status(), add="+")
        self._fit_header_status()

        # ---- 警示条 ----
        self.banner = tk.Label(outer, text="", fg="#101318", bg="#f1c40f",
                               anchor="w", justify="left", padx=8, pady=4, wraplength=self.width - 26)
        self.regfont(self.banner, FONT_CN, 9, "bold")

        # ---- 监控种类筛选栏（启用两类及以上时显示） ----
        self._filterbar = tk.Frame(outer, bg=BG)
        self._filter_lbls = {}
        for _key, _label in (("all", "全部"), (2, "角色"), (3, "外观"), (4, "家园蓝图")):
            _lbl = tk.Label(self._filterbar, text=_label, fg=MUTED, bg=CARD, cursor="hand2", padx=7, pady=3)
            self.regfont(_lbl, FONT_CN, 9, "bold")
            _lbl.bind("<Button-1>", lambda e, k=_key: self.set_type_filter(k))
            self._filter_lbls[_key] = _lbl

        # ---- 列表区（可滚动） ----
        body_wrap = tk.Frame(outer, bg=BG)
        self._body_wrap = body_wrap
        # 注意：这里暂不 pack。固定页脚必须比可伸缩列表更早分配到高度，
        # 否则窗口较矮又弹出警示条时，页脚的「手机看板 / 设置」会被挤出窗口。
        # 用 grid 而不是“先 pack 画布再 pack 滚动条”：pack 顺序会让后 pack 的滚动条被挤成 0 宽，
        # 导致列表超出高度时没有滚动条、最后一行被裁掉。
        # 滚动条槽固定占 6px（即使暂时不需要滚动也保留空槽），滚动条出现/消失时卡片宽度不跳动。
        body_wrap.grid_rowconfigure(0, weight=1)
        body_wrap.grid_columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(body_wrap, bg=BG, highlightthickness=0, bd=0, height=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self._vsb_gutter = tk.Frame(body_wrap, bg=BG, width=6, height=1)
        self._vsb_gutter.grid(row=0, column=1, sticky="ns")
        self._vsb_gutter.grid_propagate(False)
        self.vsb = SlimScrollbar(self._vsb_gutter, command=self.canvas.yview, width=6)
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.body = tk.Frame(self.canvas, bg=BG)
        self._body_win = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._body_win, width=e.width))
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)
        self.placeholder = tk.Label(self.body, text="等待浏览器上报关注列表…\n请在 Edge/Chrome 打开万宝楼关注页并启用油猴脚本",
                                    fg=MUTED, bg=BG, justify="left", wraplength=self.width - 40)
        self.regfont(self.placeholder, FONT_CN, 10)
        self.placeholder.grid(row=0, column=0, sticky="w", pady=10)
        self.others_lbl = None

        # ---- 底部（先占位：窗口变矮或弹出警示条的优先级高于列表内容） ----
        # 细分割线把“可滚动的列表视口”和固定页脚分开，避免末行文字被裁切后紧贴页脚显得错位
        self._foot_sep = tk.Frame(outer, bg=LINE, height=1)
        foot = tk.Frame(outer, bg=BG)
        self._foot = foot
        foot.pack(side="bottom", fill="x", padx=(17, 18), pady=(4, 7))
        self._foot_sep.pack(side="bottom", fill="x", padx=(10, 10))
        self.ip = bs.lan_ip()
        self.lan_lbl = tk.Label(foot, text="", fg=ACCENT, bg=BG, cursor="hand2", anchor="w")
        self.regfont(self.lan_lbl, FONT_CN, 9)
        self.lan_lbl.pack(side="left")
        self.lan_lbl.bind("<Button-1>", lambda e: self.open_board())
        self.cfg_lbl = tk.Label(foot, text="设置", fg=MUTED, bg=BG, cursor="hand2")
        self.regfont(self.cfg_lbl, FONT_CN, 9)
        self.cfg_lbl.pack(side="right")
        self.cfg_lbl.bind("<Button-1>", lambda e: self.open_settings())
        self._refresh_lan_lbl()
        # 列表最后 pack：只吃固定标题栏 / 警示条 / 筛选栏 / 页脚之外剩下的空间
        body_wrap.pack(side="top", fill="both", expand=True, padx=(10, 4), pady=(2, 2))
        self._refresh_filter_tabs([])

        # ---- 右下角缩放手柄（拖动调整窗口大小） ----
        self._grip = tk.Label(outer, text="◢", fg=GRAY, bg=BG, cursor="size_nw_se")
        self.regfont(self._grip, "Segoe UI Symbol", 10)
        self._grip.place(relx=1.0, rely=1.0, x=-3, y=-1, anchor="se")
        self._grip.bind("<ButtonPress-1>", self._resize_start)
        self._grip.bind("<B1-Motion>", self._resize_move)
        self._grip.bind("<ButtonRelease-1>", self._resize_end)

        # 初始位置
        self.root.update_idletasks()
        x = wcfg.get("x")
        y = wcfg.get("y")
        if x is None or y is None:
            x = self.root.winfo_screenwidth() - self.width - 26
            y = 110
        self.pos_x, self.pos_y = int(x), int(y)
        self.root.geometry(f"{self.width}x{self.height_needed()}+{self.pos_x}+{self.pos_y}")
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._build_mini()

        # 托盘
        self._ui_q = queue.Queue()
        try:
            self._start_tray()
        except Exception as e:
            bs.log(f"托盘启动失败（不影响使用）: {e}")
            self.tray_icon = None
            self.btn_hide.pack_forget()

        self.root.after(100, self._drain_ui)
        self.root.after(120, self._poll_alerts)
        self.root.after(150, self._tick)

    def fnt(self, family, size, *styles):
        """按主界面字体档位缩放字号"""
        s = max(7, int(round(size * self.font_scale)))
        return (family, s) + tuple(styles)

    def regfont(self, widget, family, size, *styles):
        """登记主界面控件的基础字体，切换字号档位时统一刷新"""
        self._font_widgets.append((widget, family, size, styles))
        try:
            widget.configure(font=self.fnt(family, size, *styles))
        except Exception:
            pass
        return widget

    def apply_font_scale(self):
        alive = []
        for widget, family, size, styles in self._font_widgets:
            try:
                if widget.winfo_exists():
                    widget.configure(font=self.fnt(family, size, *styles))
                    alive.append((widget, family, size, styles))
            except Exception:
                pass
        self._font_widgets = alive
        self._order_sig = None  # 触发列表行按新字号重建
        self._fit_header_status()

    def _fit_header_status(self):
        """标题栏宽度不足时收起状态文字，保证右侧操作区（小窗/置顶/收起/退出）完整显示。

        状态点颜色始终保留，详细原因由警示条展示；窗口拉宽后状态文字会自动恢复。
        """
        try:
            hw = self._head.winfo_width()
            if hw <= 1:
                hw = max(1, self.width - 20)
            avail = hw - self._head_right.winfo_reqwidth()
            used = self.dot.winfo_reqwidth() + 3 + self.title_lbl.winfo_reqwidth()
            try:
                text_w = tkfont.Font(font=self.status_lbl.cget("font")).measure(self._status_text)
                need = text_w + 14  # 标签内边距 + 8px 与标题的间隔
            except Exception:
                need = self.status_lbl.winfo_reqwidth() + 8
            want = (used + need <= avail)
            if want != self._status_packed:
                if want:
                    self.status_lbl.pack(side="left", padx=(8, 0))
                else:
                    self.status_lbl.pack_forget()
                self._status_packed = want
        except Exception:
            pass

    def _set_status(self, text, fg):
        self._status_text = text
        self._status_fg = fg
        try:
            self.status_lbl.configure(text=text, fg=fg)
        except Exception:
            pass
        self._fit_header_status()

    def _tip_hide(self):
        try:
            if self._tip_win is not None:
                self._tip_win.destroy()
        except Exception:
            pass
        self._tip_win = None

    def _tip_show(self, widget, text):
        self._tip_hide()
        try:
            tip = tk.Toplevel(self.root)
            tip.overrideredirect(True)
            tip.configure(bg=LINE)
            try:
                tip.attributes("-topmost", True)
            except Exception:
                pass
            lbl = tk.Label(tip, text=text, fg="#f7f9fc", bg=TIP_BG,
                           font=(FONT_CN, 9), padx=9, pady=4)
            lbl.pack(padx=1, pady=1)
            tip.update_idletasks()
            tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
            x = widget.winfo_rootx() + widget.winfo_width() // 2 - tw // 2
            x = max(4, min(x, self.root.winfo_screenwidth() - tw - 4))
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            tip.geometry(f"+{x}+{y}")
            self._tip_win = tip
        except Exception:
            self._tip_win = None

    def focus_item(self, iid):
        """点选主界面某条商品：通知浏览器端高亮该行，并把万宝楼窗口拉到最前"""
        self._stop_shake_for_item(iid)
        f = None
        req_ts = 0
        try:
            self.store.set_focus(iid)
            f = self.store.get_focus()
            req_ts = int((f or {}).get("ts") or 0)
            self._focus_req_ts = req_ts
        except Exception as e:
            bs.log(f"设置高亮失败: {e}")
        focus_edge(f)
        target = _last_focused_target
        if req_ts and f and target:
            try:
                self.root.after(450, lambda ts=req_ts, tgt=target: self._ensure_focus_tab(ts, tgt, 0))
            except Exception:
                pass

    def _ensure_focus_tab(self, req_ts, target, attempt=0):
        """当前标签不是万宝楼关注页时：若浏览器扩展在线，等扩展切到已打开的关注标签；
        无扩展或扩展超时未响应时，退回原来的同浏览器新开关注页方案。"""
        try:
            cur = self.store.get_focus()
            if not cur or int(cur.get("ts") or 0) != int(req_ts):
                return
            st = self.store.state()
            fd = st.get("focusDiag") or {}
            status = str(fd.get("status") or "")
            fd_ts = int(fd.get("ts") or 0)
            if fd_ts == int(req_ts) and status in (
                    "received", "highlighted", "retrying", "cross-tab-nav", "not-found",
                    "extension-switched"):
                return
            ext_conn = bool((st.get("extension") or {}).get("connected"))
            # 只有扩展明确报错才立即兜底；多个浏览器同时装了扩展时，没有万宝楼标签或没抢到接管权
            # 只代表这一个浏览器处理不了，应继续等其它扩展切页或页面高亮，超时后再新开标签。
            ext_failed = fd_ts == int(req_ts) and status == "extension-error"
            # extension-wait / extension-switching / extension-no-tab / extension-claim-failed 都不是终态：
            # 继续轮询等扩展切完或页面高亮，超时后兜底新开带 wbl_focus_ts 的关注页标签。
            if ext_conn and not ext_failed and attempt < 8:
                self.root.after(550, lambda: self._ensure_focus_tab(req_ts, target, attempt + 1))
                return
            title = ""
            try:
                user32 = _win_user32()
                fg = int(user32.GetForegroundWindow() or 0)
                if fg:
                    _, title, _ = _window_meta(user32, fg)
            except Exception:
                title = ""
            if "万宝楼" in title and attempt < 2 and not ext_failed:
                self.root.after(1400, lambda: self._ensure_focus_tab(req_ts, target, attempt + 1))
                return
            url = follow_focus_url(cur)
            _open_url_in_browser(target, url)
        except Exception as e:
            try:
                bs.log(f"切到关注页失败: {e}")
            except Exception:
                pass

    def _build_mini(self):
        """创建默认「最近开抢」迷你倒计时窗，并恢复上次打开的商品专属小窗"""
        wcfg = self.cfg.get("widget") or {}
        mx, my = wcfg.get("mini_x"), wcfg.get("mini_y")
        if mx is None or my is None:
            mx = self.pos_x - 214
            my = self.pos_y
            if mx < 10:
                mx = min(self.root.winfo_screenwidth() - 200, self.pos_x + self.width + 14)
        self.mini_win = MiniWin(self, "__nearest__", mx, my)
        self.mini_win.product_name = "最近开抢"
        self.mini_wins = {"__nearest__": self.mini_win}
        self.item_minis = {}
        self._mini_target_id = None
        if not self.mini_show:
            self.mini_win.hide()
        # 恢复上次打开的商品专属小窗（主界面右键创建的那些）
        try:
            for iid in (wcfg.get("item_minis") or []):
                iid = str(iid)
                if iid and iid != "__nearest__" and iid not in self.item_minis:
                    self._create_item_mini(iid, persist=False)
            self._sync_mini_names()
        except Exception as e:
            bs.log(f"恢复商品小窗失败: {e}")

    def _item_mini_default_pos(self, iid):
        wcfg = self.cfg.setdefault("widget", {})
        posmap = wcfg.get("item_mini_pos") or {}
        p = posmap.get(str(iid)) if isinstance(posmap, dict) else None
        if isinstance(p, (list, tuple)) and len(p) == 2:
            try:
                return int(p[0]), int(p[1])
            except (TypeError, ValueError):
                pass
        n = len(getattr(self, "item_minis", {}))
        # 默认小窗在上方，商品专属小窗依次向下错开，避免叠在一起
        x = max(10, self.pos_x - 214)
        y = self.pos_y + 60 + n * 62
        sh = self.root.winfo_screenheight()
        if y > sh - 140:
            x = max(10, self.pos_x - 214 - (n + 1) * 124)
            y = self.pos_y + (n % 5) * 62
        return x, y

    def _create_item_mini(self, iid, persist=True):
        iid = str(iid)
        if iid in self.item_minis:
            win = self.item_minis[iid]
            win.show()
            return win
        x, y = self._item_mini_default_pos(iid)
        win = MiniWin(self, iid, x, y)
        self.item_minis[iid] = win
        self.mini_wins[iid] = win
        win.show()
        # 立即用现有数据刷新一次，避免首次显示 --:--:--
        try:
            now = int(time.time() * 1000)
            with self.engine.lock:
                flash = dict(self.engine.flash_until)
            self._update_item_mini(win, now, self.store.items, flash)
            self._sync_mini_names()
        except Exception:
            pass
        if persist:
            wcfg = self.cfg.setdefault("widget", {})
            lst = [str(x) for x in (wcfg.get("item_minis") or [])]
            if iid not in lst:
                lst.append(iid)
            wcfg["item_minis"] = lst
            bs.save_config(self.cfg)
        return win

    def open_item_mini(self, iid):
        """主界面右键某条商品：为该商品创建/显示专属倒计时小窗"""
        iid = str(iid)
        win = self.item_minis.get(iid)
        if win is not None:
            win.show()
            win.stop_shake()
            return
        self._create_item_mini(iid, persist=True)

    def close_item_mini(self, iid):
        iid = str(iid)
        win = self.item_minis.pop(iid, None)
        self.mini_wins.pop(iid, None)
        if win is not None:
            win.destroy()
        self._sync_mini_names()
        try:
            wcfg = self.cfg.setdefault("widget", {})
            wcfg["item_minis"] = [str(x) for x in (wcfg.get("item_minis") or []) if str(x) != iid]
            posmap = wcfg.get("item_mini_pos")
            if isinstance(posmap, dict) and iid in posmap:
                posmap.pop(iid, None)
            bs.save_config(self.cfg)
        except Exception:
            pass

    def on_mini_moved(self, win):
        try:
            wcfg = self.cfg.setdefault("widget", {})
            if win.key == "__nearest__":
                wcfg["mini_x"], wcfg["mini_y"] = win.pos_x, win.pos_y
            else:
                posmap = wcfg.setdefault("item_mini_pos", {})
                posmap[str(win.key)] = [int(win.pos_x), int(win.pos_y)]
            bs.save_config(self.cfg)
        except Exception:
            pass

    def on_mini_clicked(self, win):
        if win.key == "__nearest__":
            tid = getattr(self, "_mini_target_id", None)
            if tid:
                self.focus_item(tid)
            else:
                focus_edge()
        else:
            self.focus_item(win.key)

    def show_mini_menu(self, win, e):
        m = tk.Menu(win.top, tearoff=0, bg=CARD, fg=TXT, activebackground=ACCENT, activeforeground=ACCENT_FG,
                    font=(FONT_CN, 10))
        m.add_command(label="打开主界面", command=lambda: self.root.after(0, self.show_main))
        m.add_separator()
        if win.key == "__nearest__":
            m.add_command(label="隐藏迷你倒计时", command=lambda: self.root.after(0, self.toggle_mini))
        else:
            iid = win.key
            m.add_command(label="关闭该商品倒计时", command=lambda: self.root.after(0, lambda: self.close_item_mini(iid)))
        m.add_command(label="打开万宝楼", command=focus_edge)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def toggle_mini(self):
        self.mini_show = not self.mini_show
        try:
            win = self.mini_win
            if self.mini_show:
                win.top.deiconify()
                top = bool(self.cfg.get("widget", {}).get("always_on_top", True))
                win.top.attributes("-topmost", True)
                if not top:
                    self.root.after(200, lambda: self._safe_mini_topmost(False))
                win.geometry()
                win.top.lift()
            else:
                win.hide()
            self._sync_mini_names()
        except Exception:
            pass
        try:
            self.btn_mini.configure(fg=ACCENT if self.mini_show else MUTED)
        except Exception:
            pass
        try:
            wc = self.cfg.setdefault("widget", {})
            wc["mini_show"] = self.mini_show
            bs.save_config(self.cfg)
        except Exception:
            pass

    def _safe_mini_topmost(self, on):
        try:
            self.mini_win.set_topmost(on)
        except Exception:
            pass

    def _stop_all_mini_shakes(self):
        for win in list(getattr(self, "mini_wins", {}).values()):
            try:
                win.stop_shake()
            except Exception:
                pass

    def _stop_shake_for_item(self, iid):
        """只停止与该商品关联的小窗抖动，不影响其他小窗的独立动画"""
        if iid is None:
            return
        iid = str(iid)
        try:
            if getattr(self, "_mini_target_id", None) is not None and str(self._mini_target_id) == iid:
                if hasattr(self, "mini_win"):
                    self.mini_win.stop_shake()
            win = getattr(self, "item_minis", {}).get(iid)
            if win is not None:
                win.stop_shake()
        except Exception:
            pass

    def _shake_for_item(self, iid):
        """某个商品的倒计时档位触发时：显示它的商品小窗抖动；默认小窗若正显示它也同步抖动"""
        if not iid:
            return
        iid = str(iid)
        try:
            if getattr(self, "mini_show", True) and getattr(self, "_mini_target_id", None) == iid:
                self.mini_win.start_shake()
            win = getattr(self, "item_minis", {}).get(iid)
            if win is not None:
                win.start_shake()
        except Exception as e:
            bs.log(f"迷你倒计时抖动异常: {e}")

    def _sync_mini_names(self):
        """仅在当前可见悬浮球多于一个时显示各球商品名；单个时隐藏名称只留倒计时。"""
        try:
            wins = [win for win in list(getattr(self, "mini_wins", {}).values()) if win.is_visible()]
            show = len(wins) > 1
            for win in wins:
                name = getattr(win, "product_name", "")
                if not name:
                    name = "最近开抢" if win.key == "__nearest__" else f"商品 {win.key}"
                win.set_name(name, show)
        except Exception as e:
            bs.log(f"迷你倒计时名称同步异常: {type(e).__name__}: {e}")

    def _update_item_mini(self, win, now, items, flash):
        it = None
        for x in items or []:
            if str(x.get("id")) == str(win.key):
                it = x
                break
        if it is None:
            if not win.product_name:
                win.product_name = f"商品 {win.key}"
            win.set_text("--:--:--", GRAY, False)
            return
        win.product_name = str(it.get("name") or "未知商品")
        thresholds = sorted(bs.normalize_thresholds(self.cfg.get("thresholds_sec")))  # 升序 [10,60,600]
        t_min = thresholds[0]
        t_mid = thresholds[min(1, len(thresholds) - 1)]
        t_major = thresholds[-1]
        state = int(it.get("state") or 0)
        dl = it.get("deadline")
        fl = flash.get(str(win.key)) or 0
        if state == 5:
            if fl > now:
                win.set_text("开抢!", RED, True)
            else:
                win.set_text("在售中", RED, False)
        elif state in (2, 3):
            if not dl:
                win.set_text("--:--:--", GRAY, False)
                return
            rem = dl - now
            if rem <= 0:
                win.set_text("开抢!", RED, True)
            else:
                col = TXT
                if rem <= t_min * 1000:
                    col = RED
                elif rem <= t_mid * 1000:
                    col = ORANGE
                elif rem <= t_major * 1000:
                    col = YELLOW
                win.set_text(fmt_cd(rem), col, rem <= MINI_BIG_MS)
        elif state == 6:
            win.set_text("已售出", GRAY, False)
        else:
            txt = it.get("stateText") or "已下架"
            win.set_text(txt[:4], GRAY, False)

    def _update_minis(self, now, active, has_snap, all_items=None):
        try:
            if not hasattr(self, "mini_win"):
                return
            upcoming = [it for it in active if it.get("state") in (2, 3) and it.get("deadline")]
            try:
                with self.engine.lock:
                    flash = dict(self.engine.flash_until)
            except Exception:
                flash = {}
            # 默认小窗（右上角 ⏱）：始终显示最近开抢的那条商品
            flashed = [it for it in active if (flash.get(str(it.get("id"))) or 0) > now]
            thresholds = sorted(bs.normalize_thresholds(self.cfg.get("thresholds_sec")))  # 升序 [10,60,600]
            t_min = thresholds[0]
            t_mid = thresholds[min(1, len(thresholds) - 1)]
            t_major = thresholds[-1]
            fg = TXT
            big = False
            target_name = ""
            if flashed and has_snap:
                hit = max(flashed, key=lambda it: flash.get(str(it.get("id")), 0))
                self._mini_target_id = hit.get("id")
                target_name = str(hit.get("name") or "未知商品")
                text = "开抢!"
                fg = RED
                big = True
            elif upcoming and has_snap:
                nxt = min(upcoming, key=lambda it: it["deadline"])
                self._mini_target_id = nxt.get("id")
                target_name = str(nxt.get("name") or "未知商品")
                rem = nxt["deadline"] - now
                if rem <= MINI_BIG_MS:
                    big = True
                if rem <= 0:
                    text = "开抢!"
                    fg = RED
                else:
                    text = fmt_cd(rem)
                    if rem <= t_min * 1000:
                        fg = RED
                    elif rem <= t_mid * 1000:
                        fg = ORANGE
                    elif rem <= t_major * 1000:
                        fg = YELLOW
            else:
                text = "--:--:--"
                fg = GRAY
                self._mini_target_id = None
            self.mini_win.product_name = target_name or "最近开抢"
            self.mini_win.set_text(text, fg, big)
            # 商品专属小窗
            if all_items is None:
                all_items = active
            for win in list(self.item_minis.values()):
                try:
                    self._update_item_mini(win, now, all_items, flash)
                except Exception as e:
                    bs.log(f"商品小窗刷新异常: {e}")
            self._sync_mini_names()
        except Exception as e:
            bs.log(f"迷你倒计时刷新异常: {type(e).__name__}: {e}")

    # ---------- 托盘 ----------
    def _apply_window_icon(self):
        """设置窗口/任务栏图标为万宝楼页签图标（wbl.ico）；资源缺失时保持 Tk 默认图标。"""
        ico = asset_path("wbl.ico")
        if not ico:
            return
        try:
            self.root.iconbitmap(default=ico)
        except Exception:
            try:
                self.root.iconbitmap(ico)
            except Exception:
                pass

    def _load_tray_icon(self):
        """托盘图标使用万宝楼页签图标（透明 PNG）；文件缺失时退回内置绘制的圆形倒计时图标。"""
        png = asset_path("wbl_icon.png")
        if png:
            try:
                from PIL import Image
                im = Image.open(png).convert("RGBA")
                im.load()
                return im
            except Exception as e:
                try:
                    bs.log(f"加载托盘图标失败，使用内置图标: {e}")
                except Exception:
                    pass
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=(18, 21, 28, 255), outline=(25, 181, 201, 255), width=4)
        d.polygon([(32, 14), (44, 28), (40, 28), (40, 40), (24, 40), (24, 28), (20, 28)], fill=(241, 196, 15, 255))
        d.ellipse((28, 42, 36, 50), fill=(241, 196, 15, 255))
        return img

    def _start_tray(self):
        import pystray
        img = self._load_tray_icon()
        menu = pystray.Menu(
            pystray.MenuItem("显示 / 隐藏", lambda icon, item: self._ui_q.put(self.toggle_show), default=True),
            pystray.MenuItem("显示 / 隐藏迷你倒计时", lambda icon, item: self._ui_q.put(self.toggle_mini)),
            pystray.MenuItem("置顶开关", lambda icon, item: self._ui_q.put(self.toggle_pin)),
            pystray.MenuItem("打开手机看板", lambda icon, item: self._ui_q.put(self.open_board)),
            pystray.MenuItem("打开设置", lambda icon, item: self._ui_q.put(self.open_settings)),
            pystray.MenuItem("退出", lambda icon, item: self._ui_q.put(self.quit)),
        )
        self.tray_icon = pystray.Icon("wbl_monitor", img, "万宝楼开抢监控", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    # ---------- 窗口操作 ----------
    def _drag_start(self, e):
        self._drag = (e.x_root - self.pos_x, e.y_root - self.pos_y)

    def _drag_move(self, e):
        if not self._drag:
            return
        self.pos_x = e.x_root - self._drag[0]
        self.pos_y = e.y_root - self._drag[1]
        self.root.geometry(f"+{self.pos_x}+{self.pos_y}")

    def _max_h(self):
        return max(MIN_H, self.root.winfo_screenheight() - 140)

    def _resize_start(self, e):
        self._resize = (e.x_root, e.y_root, self.width, self.root.winfo_height())
        self._size_before = (self.width, self.manual_h)

    def _resize_move(self, e):
        if not self._resize:
            return
        sx, sy, sw, sh = self._resize
        max_w = max(MIN_W, self.root.winfo_screenwidth() - 40)
        nw = max(MIN_W, min(max_w, sw + (e.x_root - sx)))
        nh = max(MIN_H, min(self._max_h(), sh + (e.y_root - sy)))
        self.width = nw
        self.manual_h = nh
        self.root.geometry(f"{nw}x{nh}+{self.pos_x}+{self.pos_y}")
        self.banner.configure(wraplength=max(120, nw - 26))
        self.placeholder.configure(wraplength=max(120, nw - 40))
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        if self.vsb.winfo_manager():
            self.vsb.pack_configure()

    def _resize_end(self, _e=None):
        if not self._resize:
            return
        self._resize = None
        try:
            wcfg = self.cfg.setdefault("widget", {})
            wcfg["width"], wcfg["height"] = self.width, self.manual_h
            bs.save_config(self.cfg)
        except Exception:
            pass
        self._apply_geometry()

    def _on_wheel(self, e):
        try:
            # bind_all 会收到整个程序所有窗口的滚轮事件；只处理主窗口自己的事件，
            # 否则设置窗口、迷你倒计时小窗滚动时也会带着主列表一起滚。
            w = getattr(e, "widget", None)
            if w is not None:
                try:
                    if w.winfo_toplevel() is not self.root:
                        return
                except Exception:
                    pass
            if self.body.winfo_reqheight() > self.canvas.winfo_height():
                self.canvas.yview_scroll(int(-1 * (e.delta / 120)) * 2, "units")
        except Exception:
            pass

    def height_needed(self):
        self.root.update_idletasks()
        max_h = self._max_h()
        if self.manual_h is not None:
            h = max(MIN_H, min(max_h, int(self.manual_h)))
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
            if not self.vsb.winfo_manager() and self.body.winfo_reqheight() > self.canvas.winfo_height() - 4:
                self.vsb.pack(side="right", fill="y")
            elif self.vsb.winfo_manager() and self.body.winfo_reqheight() <= self.canvas.winfo_height():
                self.vsb.pack_forget()
            return h
        chrome = self._head.winfo_reqheight() + self._foot.winfo_reqheight() + 24
        if self.banner.winfo_ismapped():
            chrome += self.banner.winfo_reqheight() + 6
        if getattr(self, "_filter_visible", False):
            chrome += self._filterbar.winfo_reqheight() + 6
        content = self.body.winfo_reqheight() + 8
        if chrome + content > max_h:
            h = max_h
            if not self.vsb.winfo_manager():
                self.vsb.pack(side="right", fill="y")
        else:
            h = max(MIN_H, chrome + content)
            if self.vsb.winfo_manager():
                self.vsb.pack_forget()
                self.canvas.yview_moveto(0)
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        return h

    def toggle_sold(self):
        self._stop_all_mini_shakes()
        self.sold_collapsed = not self.sold_collapsed
        try:
            self.cfg.setdefault("widget", {})["sold_collapsed"] = self.sold_collapsed
            bs.save_config(self.cfg)
        except Exception:
            pass
        self._order_sig = None

    def set_type_filter(self, key):
        """主界面筛选栏切换监控种类（全部 / 角色 / 外观 / 家园蓝图）"""
        if key != "all":
            try:
                key = int(key)
            except (TypeError, ValueError):
                key = "all"
            if key not in bs.enabled_monitor_types(self.cfg):
                key = "all"
        if key == self.type_filter:
            return
        self.type_filter = key
        self._order_sig = None
        self._filter_sig = None

    def _refresh_filter_tabs(self, items):
        """根据启用的监控种类和当前筛选刷新顶部筛选栏；返回值表示筛选栏显隐是否变化"""
        enabled = sorted(bs.enabled_monitor_types(self.cfg))
        if self.type_filter != "all" and self.type_filter not in enabled:
            self.type_filter = "all"
        counts = {"all": 0}
        for k in enabled:
            counts[k] = 0
        for it in items or []:
            try:
                tp = int(it.get("type") or 3)
            except (TypeError, ValueError):
                tp = 3
            counts["all"] += 1
            if tp in counts:
                counts[tp] += 1
        show_bar = len(enabled) >= 2
        sig = (show_bar, tuple(enabled), tuple(counts.get(k, 0) for k in ["all"] + enabled), str(self.type_filter))
        if sig == self._filter_sig:
            return False
        self._filter_sig = sig
        names = {"all": "全部", 2: "角色", 3: "外观", 4: "家园蓝图"}
        visible = (["all"] + enabled) if show_bar else []
        for k, lbl in self._filter_lbls.items():
            if k not in visible:
                try:
                    lbl.pack_forget()
                except Exception:
                    pass
                continue
            txt = f"{names.get(k, str(k))} {counts.get(k, 0)}"
            active = (k == self.type_filter)
            try:
                lbl.configure(text=txt, fg=(ACCENT_FG if active else MUTED), bg=(ACCENT if active else CARD))
                lbl.pack(side="left", padx=(0, 5))
            except Exception:
                pass
        was_packed = bool(self._filterbar.winfo_manager())
        try:
            if show_bar:
                if not was_packed:
                    self._filterbar.pack(fill="x", padx=(10, 14), pady=(0, 4), before=self._body_wrap)
            else:
                if was_packed:
                    self._filterbar.pack_forget()
        except Exception:
            pass
        self._filter_visible = bool(show_bar)
        return was_packed != bool(show_bar)

    def _apply_geometry(self):
        h = self.height_needed()
        self.root.geometry(f"{self.width}x{h}+{self.pos_x}+{self.pos_y}")
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def url(self):
        token = bs.ensure_board_token(self.cfg)
        return f"http://{self.ip}:{self.cfg.get('port', 17873)}/b/{token}/"

    def open_board(self):
        if not bool(self.cfg.get("mobile_board_enabled", False)):
            self.open_settings()
            return
        try:
            webbrowser.open(self.url())
        except Exception:
            pass

    def _refresh_lan_lbl(self):
        if bool(self.cfg.get("mobile_board_enabled", False)):
            self.lan_lbl.configure(text=f"手机看板  {self.url()}", fg=ACCENT)
        else:
            self.lan_lbl.configure(text="手机看板未开启", fg=MUTED)

    def toggle_pin(self):
        wcfg = self.cfg.setdefault("widget", {})
        on = not bool(wcfg.get("always_on_top", True))
        wcfg["always_on_top"] = on
        self.root.attributes("-topmost", on)
        try:
            for win in list(getattr(self, "mini_wins", {}).values()):
                win.set_topmost(on)
        except Exception:
            pass
        self.btn_pin.configure(fg=ACCENT if on else MUTED)
        bs.save_config(self.cfg)

    def hide_to_tray(self):
        self.root.withdraw()
        self.hidden = True

    def toggle_show(self):
        if self.hidden:
            self.root.deiconify()
            self.root.attributes("-topmost", bool(self.cfg.get("widget", {}).get("always_on_top", True)))
            self.hidden = False
        else:
            self.hide_to_tray()

    def show(self):
        # 状态告警不改变用户设定的置顶状态：保持配置里的 always_on_top，而不是临时强制置顶
        if self.hidden:
            self.root.deiconify()
            self.hidden = False
        try:
            self.root.attributes("-topmost", bool(self.cfg.get("widget", {}).get("always_on_top", True)))
        except Exception:
            pass

    def show_main(self):
        """从迷你悬浮窗右键「打开主界面」：收进托盘时恢复显示，并拉到最前、抢到焦点。"""
        try:
            if self.hidden or self.root.state() == "withdrawn":
                self.root.deiconify()
                self.hidden = False
            top = bool(self.cfg.get("widget", {}).get("always_on_top", True))
            self.root.attributes("-topmost", top)
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    def open_settings(self):
        """图形化设置窗口"""
        old = getattr(self, "_settings_win", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.deiconify(); old.lift(); old.focus_force()
                    return
            except Exception:
                pass
            self._settings_win = None
        wcfg = self.cfg.setdefault("widget", {})
        ncfg = self.cfg.setdefault("ntfy", {})
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("万宝楼开抢监控 · 设置")
        try:
            _ico = asset_path("wbl.ico")
            if _ico:
                win.iconbitmap(_ico)
        except Exception:
            pass
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        win.resizable(False, False)

        # 窗口分两部分：上方可滚动内容区 + 固定在底部的错误提示和按钮，小屏也不会把保存按钮挤出屏幕
        outer = tk.Frame(win, bg=BG)
        outer.pack(fill="both", expand=True)
        footer = tk.Frame(outer, bg=BG)
        footer.pack(side="bottom", fill="x", padx=14, pady=(0, 10))
        body = tk.Frame(outer, bg=BG)
        body.pack(side="top", fill="both", expand=True, padx=(14, 4), pady=(10, 0))
        canvas = tk.Canvas(body, bg=BG, highlightthickness=0, bd=0, relief="flat")
        vbar = tk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")
        pad = tk.Frame(canvas, bg=BG)
        pad_id = canvas.create_window((0, 0), window=pad, anchor="nw")

        def _refresh_scroll():
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass
        pad.bind("<Configure>", lambda e: _refresh_scroll())
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(pad_id, width=max(1, e.width)))

        def _on_mousewheel(event):
            try:
                first, last = canvas.yview()
                if first > 0.0 or last < 1.0:
                    delta = -120 if getattr(event, "delta", 0) > 0 else 120
                    canvas.yview_scroll(int(delta / 40), "units")
            except Exception:
                pass
            return "break"  # 吃掉滚轮事件，禁止继续传播到主界面的全局滚轮绑定
        win.bind("<MouseWheel>", _on_mousewheel)

        def section(text):
            tk.Label(pad, text=text, fg=ACCENT, bg=BG, font=(FONT_CN, 10, "bold"), anchor="w").pack(fill="x", pady=(12, 4))

        def hint(text):
            tk.Label(pad, text=text, fg=MUTED, bg=BG, font=(FONT_CN, 9), anchor="w", justify="left",
                     wraplength=378).pack(fill="x", pady=(2, 1))

        def entry_row(label, var, width_hint=0):
            row = tk.Frame(pad, bg=BG)
            row.pack(fill="x", pady=4)
            tk.Label(row, text=label, fg=TXT, bg=BG, font=(FONT_CN, 10), width=13, anchor="w").pack(side="left")
            ent = tk.Entry(row, textvariable=var, bg=CARD, fg=TXT, insertbackground=TXT, relief="flat",
                           font=(FONT_CN, 10), highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)
            ent.pack(side="left", fill="x", expand=True, ipady=5)
            return ent

        def check_row(text, var):
            cb = tk.Checkbutton(pad, text=text, variable=var, bg=BG, fg=TXT, selectcolor=CARD,
                                activebackground=BG, activeforeground=TXT, font=(FONT_CN, 10),
                                highlightthickness=0, bd=0, anchor="w", wraplength=372)
            cb.pack(fill="x", pady=3)
            return cb

        def segmented(row, var, choices):
            """分段单选按钮：选中项使用强调色底+高对比文字，未选中项保持卡片底。"""
            buttons = []

            def sync(*_args):
                for key, btn in buttons:
                    try:
                        selected = (var.get() == key)
                        btn.configure(bg=(ACCENT if selected else CARD),
                                      fg=(ACCENT_FG if selected else TXT),
                                      activebackground=(ACCENT if selected else LINE),
                                      activeforeground=(ACCENT_FG if selected else TXT),
                                      selectcolor=ACCENT)
                    except Exception:
                        pass

            for key, label in choices:
                btn = tk.Radiobutton(row, text=label, value=key, variable=var, indicatoron=0,
                                     bg=CARD, fg=TXT, selectcolor=ACCENT, activebackground=ACCENT,
                                     activeforeground=ACCENT_FG, font=(FONT_CN, 10), relief="flat",
                                     bd=0, highlightthickness=0, padx=10, pady=4, cursor="hand2",
                                     command=sync)
                btn.pack(side="left", padx=(0, 6))
                buttons.append((key, btn))
            try:
                var.trace_add("write", sync)
            except Exception:
                pass
            sync()

        # ---- 监控范围 ----
        section("监控范围")
        enabled_now = bs.enabled_monitor_types(self.cfg)
        role_var = tk.BooleanVar(value=2 in enabled_now)
        skin_var = tk.BooleanVar(value=3 in enabled_now)
        bp_var = tk.BooleanVar(value=4 in enabled_now)
        check_row("关注的角色", role_var)
        check_row("关注的外观", skin_var)
        check_row("关注的家园蓝图", bp_var)
        hint("取消勾选的种类不会显示在主界面，也没有倒计时、响铃和手机/ntfy 提醒；主界面顶部可在已启用的种类间筛选。至少保留一类，保存后立即生效")

        # ---- 提醒 ----
        section("提醒设置")
        th_var = tk.StringVar(value=", ".join(str(x) for x in (self.cfg.get("thresholds_sec") or [600, 60, 10])))
        entry_row("提醒阈值(秒)", th_var)
        hint("距公示结束多少秒时提醒，逗号分隔（默认 600, 60, 10 即 10分钟/1分钟/10秒，最多 5 档）")
        new_var = tk.BooleanVar(value=bool(self.cfg.get("new_item_alert", True)))
        sold_var = tk.BooleanVar(value=bool(self.cfg.get("sold_alert", True)))
        sound_var = tk.BooleanVar(value=bool(self.cfg.get("sound", True)))
        badge_var = tk.StringVar(value=str(bs.new_badge_ttl_ms(self.cfg) // 1000))
        check_row("有新关注的公示商品时提醒", new_var)
        check_row("关注的商品被抢走（已售出）时提醒", sold_var)
        check_row("桌面提醒音（响铃）", sound_var)
        entry_row("新标识保留(秒)", badge_var)
        hint("新加入关注列表的商品在主界面显示橙色 NEW 标识的时长（秒），默认 60 秒（1 分钟）")

        # ---- 窗口 ----
        section("窗口外观")
        # 界面字体大小（四档）
        f_row = tk.Frame(pad, bg=BG)
        f_row.pack(fill="x", pady=5)
        tk.Label(f_row, text="字体大小", fg=TXT, bg=BG, font=(FONT_CN, 10), width=13, anchor="w").pack(side="left")
        font_var = tk.StringVar(value=getattr(self, "font_level", "normal"))
        segmented(f_row, font_var, FONT_LEVEL_NAMES)
        # 皮肤 / 主题（切换后自动重启界面即时生效）
        t_row = tk.Frame(pad, bg=BG)
        t_row.pack(fill="x", pady=5)
        tk.Label(t_row, text="主题皮肤", fg=TXT, bg=BG, font=(FONT_CN, 10), width=13, anchor="w").pack(side="left")
        cur_theme = norm_theme(wcfg.get("theme"))
        theme_var = tk.StringVar(value=cur_theme)
        segmented(t_row, theme_var, THEME_NAMES)
        top_var = tk.BooleanVar(value=bool(wcfg.get("always_on_top", True)))
        check_row("窗口置顶常驻", top_var)
        op_row = tk.Frame(pad, bg=BG)
        op_row.pack(fill="x", pady=5)
        tk.Label(op_row, text="不透明度", fg=TXT, bg=BG, font=(FONT_CN, 10), width=13, anchor="w").pack(side="left")
        op_var = tk.DoubleVar(value=float(wcfg.get("opacity", 0.96)))
        tk.Scale(op_row, variable=op_var, from_=0.4, to=1.0, resolution=0.02, orient="horizontal",
                 showvalue=True, bg=BG, fg=TXT, troughcolor=CARD, activebackground=ACCENT,
                 highlightthickness=0, bd=0, length=210, font=(FONT_CN, 9)).pack(side="left", fill="x", expand=True)

        # ---- 手机看板 ----
        section("手机看板")
        board_var = tk.BooleanVar(value=bool(self.cfg.get("mobile_board_enabled", False)))
        check_row("启用手机看板（手机浏览器 / Android App 可访问）", board_var)
        hint("关闭后手机浏览器看板和 Android App 将无法连接本机看板，桌面端监控、提醒不受影响；保存后立即生效。每台电脑有独立看板地址（带专属标识），同一局域网多人使用互不干扰，手机端请使用底部完整地址")

        # ---- 手机推送 ----
        section("手机远程推送（ntfy）")
        ntfy_var = tk.BooleanVar(value=bool(ncfg.get("enabled", False)))
        check_row("启用 ntfy 推送（不在同一 Wi-Fi 也能收到提醒）", ntfy_var)
        server_var = tk.StringVar(value=str(ncfg.get("server") or "https://ntfy.sh"))
        topic_var = tk.StringVar(value=str(ncfg.get("topic") or ""))
        entry_row("服务器", server_var)
        entry_row("主题 topic", topic_var)
        hint("手机安装 ntfy App 并订阅同一个 topic（自创一串不易被猜到的字符）；不启用可留空")

        # ---- 错误提示 ----
        err_lbl = tk.Label(footer, text="", fg=RED, bg=BG, font=(FONT_CN, 9), anchor="w", justify="left", wraplength=378)
        err_lbl.pack(fill="x", pady=(0, 6))

        # ---- 按钮 ----
        btns = tk.Frame(footer, bg=BG)
        btns.pack(fill="x")

        def reset_defaults():
            role_var.set(True); skin_var.set(True); bp_var.set(True)
            th_var.set("600, 60, 10")
            new_var.set(True); sold_var.set(True); sound_var.set(True)
            badge_var.set("60")
            top_var.set(True); op_var.set(0.96)
            font_var.set("normal")
            theme_var.set("night")
            board_var.set(False)
            ntfy_var.set(False); server_var.set("https://ntfy.sh"); topic_var.set("")
            err_lbl.configure(text="已恢复默认值，点「保存并生效」后写入")

        def save():
            new_types = [tp for tp, var in ((2, role_var), (3, skin_var), (4, bp_var)) if bool(var.get())]
            if not new_types:
                err_lbl.configure(text="至少勾选一个监控种类（关注的角色 / 关注的外观 / 关注的家园蓝图）")
                return
            raw = th_var.get().replace("，", ",").replace(" ", ",").replace(";", ",")
            parts = [p for p in raw.split(",") if p.strip()]
            try:
                vals = sorted({int(p) for p in parts}, reverse=True)
            except ValueError:
                err_lbl.configure(text="提醒阈值只能填用逗号分隔的正整数秒数，例如 600, 60, 10")
                return
            if not vals or any(v <= 0 or v > 86400 for v in vals):
                err_lbl.configure(text="提醒阈值需为 1～86400 之间的整数秒数")
                return
            if len(vals) > 5:
                err_lbl.configure(text="提醒阈值最多设置 5 档")
                return
            try:
                badge_sec = int(badge_var.get().strip())
            except ValueError:
                err_lbl.configure(text="新标识保留时间只能填正整数秒数，例如 60")
                return
            if badge_sec <= 0 or badge_sec > 86400:
                err_lbl.configure(text="新标识保留时间需为 1～86400 之间的整数秒数（默认 60 秒）")
                return
            server = server_var.get().strip() or "https://ntfy.sh"
            topic = topic_var.get().strip().strip("/")
            if ntfy_var.get() and not topic:
                err_lbl.configure(text="启用 ntfy 推送时请填写主题 topic")
                return
            if topic and any(c.isspace() for c in topic):
                err_lbl.configure(text="topic 不能包含空格")
                return
            self.cfg["monitor_types"] = new_types
            if self.type_filter != "all" and self.type_filter not in new_types:
                self.type_filter = "all"
            self._order_sig = None
            self._filter_sig = None
            self.cfg["thresholds_sec"] = vals
            self.cfg["new_badge_sec"] = badge_sec
            self.cfg["new_item_alert"] = bool(new_var.get())
            self.cfg["sold_alert"] = bool(sold_var.get())
            self.cfg["sound"] = bool(sound_var.get())
            self.cfg["mobile_board_enabled"] = bool(board_var.get())
            wcfg["always_on_top"] = bool(top_var.get())
            wcfg["opacity"] = round(float(op_var.get()), 2)
            fl = font_var.get()
            if fl not in FONT_LEVELS:
                fl = "normal"
            wcfg["font_size"] = fl
            font_changed = (fl != getattr(self, "font_level", "normal"))
            new_theme = norm_theme(theme_var.get())
            theme_changed = (new_theme != cur_theme)
            wcfg["theme"] = new_theme
            self.font_level = fl
            self.font_scale = FONT_LEVELS[fl]
            ncfg["enabled"] = bool(ntfy_var.get())
            ncfg["server"] = server
            ncfg["topic"] = topic
            # 立即生效（无需重启）
            self.sound.enabled = self.cfg["sound"]
            try:
                self.root.attributes("-alpha", wcfg["opacity"])
                self.root.attributes("-topmost", wcfg["always_on_top"])
                self.btn_pin.configure(fg=ACCENT if wcfg["always_on_top"] else MUTED)
            except Exception:
                pass
            bs.save_config(self.cfg)
            try:
                self._refresh_lan_lbl()
            except Exception:
                pass
            if font_changed:
                self.apply_font_scale()
            try:
                st_now = self.store.state()
                self._refresh_filter_tabs(st_now.get("items") or [])
                self._apply_geometry()
            except Exception:
                pass
            self._settings_win = None
            win.destroy()
            if theme_changed:
                self.root.after(80, self._restart_for_theme)

        def cancel():
            self._settings_win = None
            win.destroy()

        tk.Button(btns, text="保存并生效", command=save, bg=ACCENT, fg=ACCENT_FG, activebackground=ACCENT,
                  activeforeground=ACCENT_FG, relief="flat", bd=0, font=(FONT_CN, 10, "bold"), padx=14, pady=6,
                  cursor="hand2").pack(side="right")
        tk.Button(btns, text="取消", command=cancel, bg=CARD, fg=TXT, activebackground=LINE, activeforeground=TXT,
                  relief="flat", bd=0, font=(FONT_CN, 10), padx=12, pady=6, cursor="hand2").pack(side="right", padx=(0, 8))
        tk.Button(btns, text="恢复默认", command=reset_defaults, bg=CARD, fg=MUTED, activebackground=LINE,
                  activeforeground=TXT, relief="flat", bd=0, font=(FONT_CN, 9), padx=10, pady=6,
                  cursor="hand2").pack(side="left")

        win.protocol("WM_DELETE_WINDOW", cancel)
        win.update_idletasks()
        try:
            pad.update_idletasks()
            footer.update_idletasks()
            pad_w = max(388, pad.winfo_reqwidth())
            pad_h = max(1, pad.winfo_reqheight())
            footer_h = max(1, footer.winfo_reqheight())
            max_h = max(360, self.root.winfo_screenheight() - 100)
            content_h = min(pad_h, max(180, max_h - footer_h - 36))
            canvas.configure(width=pad_w, height=content_h)
            canvas.itemconfigure(pad_id, width=pad_w)
            canvas.configure(scrollregion=(0, 0, pad_w, pad_h))
            w = pad_w + 46
            h = content_h + footer_h + 34
        except Exception:
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.pos_x - w - 14
        if x < 10:
            x = self.pos_x + self.width + 14
            if x + w > self.root.winfo_screenwidth() - 10:
                x = max(10, (self.root.winfo_screenwidth() - w) // 2)
        y = max(10, min(self.pos_y, self.root.winfo_screenheight() - h - 60))
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.focus_force()

    def _restart_for_theme(self):
        """切换主题皮肤后自动重启小组件（配置已保存），让新配色立即生效"""
        self.restart_requested = True
        self.quit()

    def quit(self):
        try:
            wcfg = self.cfg.setdefault("widget", {})
            wcfg["x"], wcfg["y"] = self.pos_x, self.pos_y
            wcfg["width"], wcfg["height"] = self.width, self.manual_h
            if hasattr(self, "mini_win"):
                wcfg["mini_x"], wcfg["mini_y"] = self.mini_win.pos_x, self.mini_win.pos_y
                wcfg["mini_show"] = self.mini_show
            if hasattr(self, "item_minis"):
                wcfg["item_minis"] = list(self.item_minis.keys())
                posmap = wcfg.setdefault("item_mini_pos", {})
                for iid, win in self.item_minis.items():
                    posmap[str(iid)] = [int(win.pos_x), int(win.pos_y)]
            bs.save_config(self.cfg)
        except Exception:
            pass
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        try:
            self.bridge.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---------- 提醒处理 ----------
    def _drain_ui(self):
        """主线程统一消费托盘线程投递的界面操作（Tkinter 非线程安全）"""
        try:
            while True:
                fn = self._ui_q.get_nowait()
                try:
                    fn()
                except Exception as e:
                    bs.log(f"托盘操作异常: {e}")
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            self.root.after(100, self._drain_ui)
        except Exception:
            pass

    def _poll_alerts(self):
        try:
            while True:
                ev = self.engine.ui_queue.get_nowait()
                kind = ev.get("kind")
                level = ev.get("level", "")
                if kind == "start":
                    self.sound.play("start")
                    # 开抢到点只响铃（小窗画面显示「开抢!」），不拉起/改变主界面状态
                elif kind == "countdown":
                    tier = ev.get("tier")
                    try:
                        urgent = (tier is not None and int(tier) <= 60)
                    except (TypeError, ValueError):
                        urgent = False
                    self.sound.play("urgent" if urgent else "warn")
                    # 提醒只响铃并让小窗抖动，不拉起/置顶/改变主界面状态；原本最小化就保持最小化，
                    # 原本置顶就保持置顶，原本未置顶也不要临时改成置顶
                    # 每到一个提醒档位，迷你倒计时窗像 QQ 窗口一样抖动一次（主界面列表不抖）
                    self._shake_for_item((ev.get("item") or {}).get("id"))
                elif kind == "login":
                    self.sound.play("error")
                    # 用户主动收起/最小化到托盘时不要因登录态告警（含其它页面误报）自动弹回屏幕
                    if not self.hidden:
                        self.show()
                elif kind == "browser_lost":
                    self.sound.play("error")
                elif kind == "sold":
                    self.sound.play("info")
                elif kind in ("new", "browser_ok", "login_ok"):
                    self.sound.play("info")
        except queue.Empty:
            pass
        self.root.after(120, self._poll_alerts)

    # ---------- 界面刷新 ----------
    def _tick(self):
        self._ping += 1
        now = int(time.time() * 1000)
        try:
            if self._ping % 4 == 0:
                remember_foreground_browser()
            if self._ping % 100 == 0:  # 偶尔刷新一次局域网 IP（切换 Wi-Fi 后）
                new_ip = bs.lan_ip()
                if new_ip != self.ip:
                    self.ip = new_ip
                    self._refresh_lan_lbl()
            self.store.engine.set_browser_online(self.store.browser_connected())
        except Exception as e:
            bs.log(f"界面计时异常: {e}")
        try:
            # 提醒计算与界面渲染分开兜底：任何计时/配置异常都不能让界面停止刷新
            self.engine.tick(self.store.items, now)
        except Exception as e:
            bs.log(f"提醒检查异常: {e}")
        try:
            self._render(now)
        except Exception as e:
            bs.log(f"界面刷新异常: {e}")
        self.root.after(150, self._tick)

    def _set_banner(self, text, bg, fg="#101318"):
        # 用 winfo_manager() 判断是否已 pack：窗口收进托盘(withdraw)后 winfo_ismapped() 恒为 0，
        # 会导致每 150ms 重复 pack 并清空 _order_sig，误触发整张列表全量重建和滚动复位。
        packed = bool(self.banner.winfo_manager())
        if text:
            self.banner.configure(text=text, bg=bg, fg=fg)
            if not packed:
                target = self._filterbar if getattr(self, "_filter_visible", False) else self._body_wrap
                self.banner.pack(fill="x", padx=10, pady=(0, 6), before=target)
                self._order_sig = None  # 布局真正变了才重新计算高度
        elif packed:
            self.banner.pack_forget()
            self._order_sig = None

    def _render(self, now):
        st = self.store.state()
        connected = st["browser"]["connected"]
        login = st["login"]
        has_snap = st["browser"]["lastSeen"] > 0

        # 状态栏
        if has_snap and connected:
            if login.get("ok"):
                self.dot.itemconfigure(self._dot_item, fill=GREEN)
                self._set_status("已登录", GREEN)
            else:
                self.dot.itemconfigure(self._dot_item, fill=RED)
                self._set_status("登录失效", RED)
        else:
            self.dot.itemconfigure(self._dot_item, fill=ORANGE)
            self._set_status("未连接浏览器", ORANGE)

        # 警示条
        diag = (st["browser"].get("diag") or {})
        script_ver = st.get("scriptVersion") or diag.get("scriptVersion") or ""
        min_ver = st.get("minScriptVersion") or getattr(bs, "MIN_USCRIPT_VERSION", "")
        fdiag = st.get("focusDiag") or diag.get("focusDiag") or {}
        focus_failed = False
        try:
            req_ts = int(getattr(self, "_focus_req_ts", 0) or 0)
            fd_ts = int(fdiag.get("ts") or 0)
            fd_at = int(fdiag.get("at") or 0)
            status = str(fdiag.get("status") or "")
            if (req_ts and fd_ts == req_ts and status in ("not-found", "ignored-path", "ignored-old")
                    and 0 <= now - fd_at <= 12000):
                focus_failed = True
            if req_ts and fd_ts == req_ts and status == "highlighted":
                self._focus_req_ts = 0
        except (TypeError, ValueError):
            focus_failed = False
        if has_snap and connected and not login.get("ok"):
            self._set_banner("⚠ 万宝楼登录已失效：请到浏览器重新登录后再抢！", RED, "#ffffff")
        elif not has_snap or not connected:
            self._set_banner("⚠ 未收到浏览器上报：请打开万宝楼关注页，并确认油猴脚本已启用", "#f1c40f", "#101318")
        elif diag.get("stale"):
            age = int((diag.get("dataAgeMs") or 0) / 1000)
            self._set_banner(f"⚠ 接口数据 {age} 秒未更新：倒计时按上次锚点估算，请检查网络或万宝楼页面", "#f1c40f", "#101318")
        elif has_snap and connected and login.get("ok") and _diag_source_none(diag):
            self._set_banner("⚠ 接口读取失败，页面也未识别到关注列表：请刷新万宝楼关注页或检查网络", "#f1c40f", "#101318")
        elif focus_failed:
            self._set_banner("⚠ 没找到刚点击的商品行：请刷新万宝楼关注页，或确认当前在对应关注分组", "#f1c40f", "#101318")
        elif has_snap and connected and _userscript_outdated(script_ver, min_ver):
            cur_txt = script_ver or "未知"
            self._set_banner(f"⚠ 油猴脚本版本过旧（当前 {cur_txt}，需 {min_ver}）：请更新脚本并刷新关注页，否则点击高亮可能失效", "#f1c40f", "#101318")
        else:
            self._set_banner("", BG)

        items_all = st["items"]
        enabled_types = sorted(bs.enabled_monitor_types(self.cfg))
        if self.type_filter != "all" and self.type_filter not in enabled_types:
            self.type_filter = "all"
        self._refresh_filter_tabs(items_all)
        items = items_all if self.type_filter == "all" else [
            it for it in items_all if int(it.get("type") or 3) == self.type_filter
        ]
        all_active = [it for it in items_all if it.get("state") in (2, 3, 5)]
        active = [it for it in items if it.get("state") in (2, 3, 5)]
        others = [it for it in items if it.get("state") not in (2, 3, 5)]
        cols = 3 if self.width >= 960 else (2 if self.width >= 640 else 1)  # 拖得越宽列数越多

        sig = (tuple((it["id"], it.get("state")) for it in active), tuple((it["id"], it.get("state")) for it in others),
               has_snap, self.sold_collapsed, cols, tuple(enabled_types), str(self.type_filter),
               bool(getattr(self, "_filter_visible", False)))
        if sig != self._order_sig:
            self._order_sig = sig
            for w in self.body.winfo_children():
                if w is not self.placeholder:
                    w.destroy()
            self.rows = {}
            for c in range(3):
                self.body.grid_columnconfigure(c, weight=(1 if c < cols else 0), uniform=("col" if c < cols else ""))
            if not has_snap:
                self.placeholder.configure(text="等待浏览器上报关注列表…\n请在 Edge/Chrome 打开万宝楼关注页并启用油猴脚本")
                self.placeholder.grid(row=0, column=0, columnspan=cols, sticky="w", pady=10)
            elif not items_all:
                self.placeholder.configure(text="关注列表里还没有商品")
                self.placeholder.grid(row=0, column=0, columnspan=cols, sticky="w", pady=10)
            elif not active and not others:
                self.placeholder.configure(text="当前筛选分类下暂无商品")
                self.placeholder.grid(row=0, column=0, columnspan=cols, sticky="w", pady=10)
            else:
                self.placeholder.grid_remove()

                def place(row, idx, base_row=0, first=False):
                    r = base_row + idx // cols
                    c = idx % cols
                    px = (0, 5) if (cols > 1 and c < cols - 1) else (0, 0)
                    row.frame.grid(row=r, column=c, sticky="nsew", padx=px, pady=(0, 4))

                for idx, it in enumerate(active):
                    row = Row(self.body, self, it["id"])
                    self.rows[it["id"]] = row
                    place(row, idx)
                grid_row = (len(active) + cols - 1) // cols
                if others:
                    arrow = "▸ 展开" if self.sold_collapsed else "▾ 收起"
                    sep = tk.Label(self.body, text=f"已售出 / 已下架（{len(others)}）　{arrow}", fg=MUTED, bg=CARD,
                                   font=self.fnt(FONT_CN, 9), anchor="w", cursor="hand2", padx=7, pady=4)
                    sep.grid(row=grid_row, column=0, columnspan=cols, sticky="ew", pady=(6, 4))
                    sep.bind("<Button-1>", lambda e: self.toggle_sold())
                    grid_row += 1
                    if not self.sold_collapsed:
                        for idx, it in enumerate(others):
                            row = Row(self.body, self, it["id"], dim=True)
                            self.rows[it["id"]] = row
                            place(row, idx, grid_row)
                            name = it.get("name") or "未知商品"
                            price = it.get("price")
                            parts = []
                            try:
                                tp_name = bs.MONITOR_TYPE_SHORT.get(int(it.get("type") or 3), "")
                            except (TypeError, ValueError):
                                tp_name = ""
                            if tp_name:
                                parts.append(tp_name)
                            if isinstance(price, (int, float)):
                                parts.append(f"¥{price:.2f}")
                            if it.get("avg30") is not None:
                                parts.append(f"均 ¥{it['avg30']:.2f}")
                            row.set_name(name)
                            row.set_sub(meta_text(parts))
                            row.cd.configure(text=it.get("stateText") or "已结束")
                            row.st.configure(text="已结束", fg=GRAY)
                self.canvas.yview_moveto(0)
            self._apply_geometry()

        flash = st.get("flash") or {}
        blink_on = (now // 250) % 2 == 0
        thresholds = st.get("thresholds") or [600, 60, 10]
        t_major = thresholds[0] if thresholds else 600
        t_mid = thresholds[min(1, len(thresholds) - 1)] if thresholds else 60
        t_min = thresholds[-1] if thresholds else 10

        for it in active:
            row = self.rows.get(it["id"])
            if not row or row.dim:
                continue
            name = it.get("name") or "未知商品"
            price = it.get("price")
            avg = it.get("avg30")
            parts = []
            try:
                tp_name = bs.MONITOR_TYPE_SHORT.get(int(it.get("type") or 3), "")
            except (TypeError, ValueError):
                tp_name = ""
            if tp_name:
                parts.append(tp_name)
            if isinstance(price, (int, float)):
                parts.append(f"¥{price:.2f}")
            if isinstance(avg, (int, float)):
                parts.append(f"均 ¥{avg:.2f}")
            if it.get("pinned"):
                parts.append("置顶")
            is_new = 0 < int(it.get("newRemainMs") or 0) <= int(st.get("newBadgeTtlMs") or bs.NEW_BADGE_MS)
            try:
                badge_mapped = bool(row.new_badge.winfo_manager())
                if is_new and not badge_mapped:
                    row.new_badge.pack(side="left", before=row.name, padx=(0, 5))
                elif not is_new and badge_mapped:
                    row.new_badge.pack_forget()
            except Exception:
                pass
            row.set_name(name)
            row.set_sub(meta_text(parts))

            state = it.get("state")
            rem = it.get("remainMs")
            fg = TXT
            bg = CARD
            cd = "--:--:--"
            st_txt = it.get("stateText") or ""
            if state == 5:
                cd = "可购买"
                fg = RED
                st_txt = "在售中，可购买"
                if blink_on:
                    bg = CARD_URGENT
            elif rem is not None:
                cd = fmt_cd(rem)
                dl = it.get("deadline")
                if dl:
                    st_txt = f"{fmt_clock(dl, now)} 开抢"
                if rem <= 0:
                    fg = RED
                    st_txt = "开抢！公示已结束"
                    if blink_on:
                        bg = CARD_URGENT
                elif rem <= t_min * 1000:
                    fg = RED
                    if blink_on:
                        bg = CARD_URGENT
                elif rem <= t_mid * 1000:
                    fg = ORANGE
                    bg = CARD_SOON
                elif rem <= t_major * 1000:
                    fg = YELLOW
                else:
                    fg = TXT
            if flash.get(it["id"], 0) > now and blink_on:
                bg = CARD_URGENT

            row.set_bg(bg)
            row.cd.configure(text=cd, fg=fg)
            row.st.configure(text=st_txt, fg=fg if fg != TXT else MUTED)

        self._update_minis(now, all_active, has_snap, items_all)

    def run(self):
        self.root.mainloop()


def main():
    # 单实例：同一登录会话只允许一个小组件，重复双击 VBS 直接退出（Windows 命名互斥量）
    if not _acquire_single_instance():
        try:
            bs.log("检测到已有小组件实例在运行，本次启动已退出")
        except Exception:
            pass
        return
    cfg = bs.load_config()
    apply_theme(norm_theme((cfg.get("widget") or {}).get("theme")))
    ui_q = queue.Queue()
    engine = bs.AlertEngine(cfg, ui_q)
    store = bs.Store(cfg, engine)
    try:
        bridge = bs.BridgeServer(cfg, store)
    except OSError as e:
        bs.log(f"端口 {cfg.get('port')} 被占用: {e}")
        _release_single_instance()
        try:
            r = tk.Tk()
            r.withdraw()
            messagebox.showwarning("万宝楼监控", f"端口 {cfg.get('port')} 已被占用：\n小组件可能已经在运行了。")
            r.destroy()
        except Exception:
            pass
        return
    bridge.start()
    bs.log(f"桥服务已启动 http://{bs.lan_ip()}:{cfg.get('port')}")
    app = WidgetApp(cfg, store, engine, bridge)
    app.run()
    if getattr(app, "restart_requested", False):
        try:
            time.sleep(0.8)  # 等旧进程释放桥端口
            # 先释放单实例互斥量，避免重启后的新进程被自己拦住
            _release_single_instance()
            script = os.path.abspath(__file__)
            subprocess.Popen([sys.executable, script], cwd=os.path.dirname(script), close_fds=True)
        except Exception:
            pass
    else:
        _release_single_instance()


if __name__ == "__main__":
    main()
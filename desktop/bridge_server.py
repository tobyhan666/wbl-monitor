#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""万宝楼关注监控 · 桌面桥服务（HTTP + 告警引擎 + 手机看板 + ntfy 推送）

职责：
  1. 接收浏览器油猴脚本 POST 上来的关注列表快照（/api/snapshot）
  2. 统一换算开抢截止时间，按阈值触发分级提醒（交给桌面小组件响铃/闪烁，同时推 ntfy）
  3. 给 Android App / 手机浏览器提供状态接口（/api/state）与手机看板页（/）
全程只读数据，不做任何下单/点击操作。
"""
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import struct
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
LOG_PATH = os.path.join(APP_DIR, "bridge.log")
USERSCRIPT_PATH = os.path.join(os.path.dirname(APP_DIR), "userscript", "wbl-monitor.user.js")

DEFAULT_CONFIG = {
    "port": 17873,
    "bind": "0.0.0.0",
    # 提前多少秒提醒（开抢时刻固定会提醒）
    "thresholds_sec": [600, 60, 10],
    # 要监控的关注分组：2=关注的角色，3=关注的外观，4=关注的家园蓝图；取消勾选的种类不显示也不提醒
    "monitor_types": [2, 3, 4],
    # 收到新关注公示 / 商品被抢走时是否提醒
    "new_item_alert": True,
    "new_badge_sec": 60,
    "sold_alert": True,
    "sound": True,
    # 浏览器端超过多少秒没有上报就视为断开（后台标签页会被浏览器节流到约 1 分钟一次，所以留足余量）
    "stale_after_sec": 90,
    # 是否允许同一局域网内的手机浏览器看板 / Android App 访问；关闭后仅本机可用
    "mobile_board_enabled": False,
    # 每台电脑首次运行自动生成的看板专属标识，手机看板地址形如 http://IP:端口/b/<board_token>/
    "board_token": "",
    "widget": {"x": None, "y": None, "width": 348, "opacity": 0.96, "always_on_top": True},
    # ntfy 手机推送（可选）：手机装 ntfy App 订阅同一个 topic 即可
    "ntfy": {"enabled": False, "server": "https://ntfy.sh", "topic": ""},
}

FOLLOW_STATE = {
    1: "已下架", 2: "公示中", 3: "公示中", 4: "已下架",
    5: "在售中", 6: "已售出", 7: "已下架", 8: "已下架",
}
MONITOR_TYPES = (2, 3, 4)  # 关注角色、关注外观、关注家园蓝图
MONITOR_TYPE_NAMES = {2: "角色", 3: "外观", 4: "家园蓝图"}
MONITOR_TYPE_SHORT = {2: "角色", 3: "外观", 4: "蓝图"}
FOCUS_TTL_MS = 30000  # 主界面点选高亮指令的有效期，给慢速打开的页面留出加载时间
EXT_HEARTBEAT_TTL_MS = 5000  # 浏览器扩展持续轮询 /api/focus 视为在线的有效期
EXT_WS_HEARTBEAT_SEC = 8     # 扩展 WebSocket 保活心跳（低于 Chrome MV3 的 30 秒空闲回收阈值）
NEW_BADGE_MS = 60 * 1000  # 新加入关注列表的商品在主界面显示「NEW」标识的默认时长（可在设置页自定义）
MIN_USCRIPT_VERSION = "1.3.22"  # 低于此版本的油猴脚本缺少快照顺序控制（tabId+seq 单请求在途）、高亮旧请求取消、精确价格匹配（1.3.21 兼容万宝楼用图标渲染 ¥ 的真实 DOM，读取 rmb 属性与勾选框商品编号；1.3.22 名称兜底不再依赖 ¥，rmb 严格按整数分解析）、全站倒计时日期时间显示修复、详情弹窗倒计时绝对定位不挤压购买按钮、高亮排除详情弹窗只落列表行（显式弹窗标记优先于文本启发式）、登录错误保留逻辑与 HTTP 401 探测/锚点清理，桌面端与手机看板会提示更新
ALERT_STATE_TTL_MS = 30 * 60 * 1000  # 提醒引擎中已离开快照的商品状态保留 30 分钟再清理（避免 DOM 兜底/分组切换误清状态导致重复提醒）
CROSS_SOURCE_DEADLINE_TOL_MS = 90 * 1000  # API 与 DOM 兜底解析同一截止时间的容差（DOM 页面倒计时常省去秒，最多差近 1 分钟），避免切源被误判为改价而重置倒计时档位
_ALERT_FIRED_KEY_RE = re.compile(r"^(.*):(?:start|t\d+)$")

# GET/POST/CORS 共用同一份来源白名单，避免只在一边放行或拦截
CORS_ALLOWED_ORIGINS = (
    "https://jx3.seasunwbl.com",
    "https://m.seasunwbl.com",
    "https://trade-api.seasunwbl.com",
)
CORS_ALLOWED_HOSTS = frozenset(urlparse(o).hostname for o in CORS_ALLOWED_ORIGINS)
EXTENSION_ORIGIN_PREFIXES = ("chrome-extension://", "moz-extension://", "safari-web-extension://", "extension://")


def _is_extension_origin(origin):
    o = (origin or "").strip().lower()
    if not o:
        return False
    return any(o.startswith(p) and len(o) > len(p) for p in EXTENSION_ORIGIN_PREFIXES)


def _is_allowed_web_origin(origin):
    """是否命中万宝楼页面白名单（仅 https；允许 jx3 的子域名）。"""
    o = (origin or "").strip()
    try:
        u = urlparse(o)
        scheme = (u.scheme or "").lower()
        host = (u.hostname or "").lower()
    except Exception:
        return False
    if scheme != "https" or not host:
        return False
    return host in CORS_ALLOWED_HOSTS or host.endswith(".jx3.seasunwbl.com")


def _alert_fired_owner(key):
    """从 fired 键（id:start / id:t600）解析所属商品 id；id 本身可包含冒号（如 dom:名称#价格）"""
    m = _ALERT_FIRED_KEY_RE.match(str(key))
    return m.group(1) if m else None

BOARD_FAIL_WINDOW_SEC = 60.0
BOARD_FAIL_LIMIT = 12
_BOARD_FAIL_LOCK = threading.Lock()
_BOARD_FAILS = {}  # ip -> [失败次数, 窗口结束时间]


def _cfg_bool(v, default):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t in ("1", "true", "yes", "on"):
            return True
        if t in ("0", "false", "no", "off", ""):
            return False
    return default


def _cfg_int(v, default, lo, hi):
    if v is None or isinstance(v, bool):
        return default
    try:
        if isinstance(v, float):
            if not v.is_integer():
                return default
            n = int(v)
        elif isinstance(v, str):
            t = v.strip()
            if not t or "." in t or "e" in t.lower():
                return default
            n = int(t)
        else:
            n = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    if n < lo or n > hi:
        return default
    return n


def normalize_thresholds(raw):
    """把 thresholds_sec 统一成降序整数列表；任何非法项都回落到默认三档。"""
    default = list(DEFAULT_CONFIG["thresholds_sec"])
    if isinstance(raw, str):
        raw = [p.strip() for p in raw.replace("，", ",").replace(";", ",").split(",") if p.strip()]
    if not isinstance(raw, (list, tuple)) or not raw:
        return default
    vals = []
    for v in raw:
        if v is None or isinstance(v, bool):
            return default
        if isinstance(v, float):
            if not v.is_integer():
                return default
            n = int(v)
        elif isinstance(v, str):
            t = v.strip()
            if not t or "." in t or "e" in t.lower():
                return default
            try:
                n = int(t)
            except ValueError:
                return default
        else:
            try:
                n = int(v)
            except (TypeError, ValueError, OverflowError):
                return default
        if n < 1 or n > 86400:
            return default
        vals.append(n)
    vals = sorted(set(vals), reverse=True)
    if not vals or len(vals) > 5:
        return default
    return vals


def normalize_stale_after(raw):
    return _cfg_int(raw, int(DEFAULT_CONFIG["stale_after_sec"]), 1, 86400)


def stale_after_ms(cfg):
    return normalize_stale_after((cfg or {}).get("stale_after_sec")) * 1000.0


def _to_int(v, default=0):
    if v is None or isinstance(v, bool):
        return int(v) if isinstance(v, bool) else default
    try:
        if isinstance(v, str):
            t = v.strip()
            if not t:
                return default
            return int(float(t))
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _to_ms(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if f != f or f in (float("inf"), float("-inf")) or f <= 0:
        return None
    return int(f)


def normalize_config(cfg):
    """逐字段归一化配置，避免手改 config.json 写错类型导致界面冻结。"""
    if not isinstance(cfg, dict):
        cfg = {}
    d = DEFAULT_CONFIG
    cfg["port"] = _cfg_int(cfg.get("port"), d["port"], 1024, 65535)
    bind = cfg.get("bind")
    cfg["bind"] = bind.strip() if isinstance(bind, str) and bind.strip() else d["bind"]
    cfg["thresholds_sec"] = normalize_thresholds(cfg.get("thresholds_sec"))
    cfg["stale_after_sec"] = normalize_stale_after(cfg.get("stale_after_sec"))
    cfg["new_badge_sec"] = _cfg_int(cfg.get("new_badge_sec"), d["new_badge_sec"], 1, 86400)
    mtypes = cfg.get("monitor_types")
    if mtypes is None:
        cfg["monitor_types"] = list(d["monitor_types"])
    else:
        if isinstance(mtypes, (int, float, str)):
            mtypes = [mtypes]
        vals = []
        if isinstance(mtypes, (list, tuple)):
            for v in mtypes:
                n = _cfg_int(v, 0, 1, 99)
                if n in MONITOR_TYPES and n not in vals:
                    vals.append(n)
        if vals:
            cfg["monitor_types"] = sorted(vals)
        else:
            # 空列表 / 全是非法项都回落到默认三类全开，与设置页「至少保留一类」约束一致
            cfg["monitor_types"] = list(d["monitor_types"])
    for k in ("new_item_alert", "sold_alert", "sound", "mobile_board_enabled"):
        cfg[k] = _cfg_bool(cfg.get(k), d[k])
    w = cfg.get("widget")
    if not isinstance(w, dict):
        w = json.loads(json.dumps(d["widget"]))
        cfg["widget"] = w
    try:
        op = float(w.get("opacity", d["widget"]["opacity"]))
        if op != op:
            raise ValueError
    except (TypeError, ValueError):
        op = float(d["widget"]["opacity"])
    w["opacity"] = max(0.4, min(1.0, op))
    if w.get("theme") not in ("night", "day"):
        w["theme"] = "night"
    if w.get("font_size") not in ("small", "normal", "large", "xlarge"):
        w["font_size"] = "normal"
    w["always_on_top"] = _cfg_bool(w.get("always_on_top"), True)
    w["mini_show"] = _cfg_bool(w.get("mini_show"), True)
    w["sold_collapsed"] = _cfg_bool(w.get("sold_collapsed"), False)
    # 窗口尺寸与坐标：手改 config.json 写错类型/越界时回落安全值，避免 int() 抛异常导致启动即退出
    w["width"] = _cfg_int(w.get("width"), d["widget"]["width"], 330, 10000)
    w["height"] = _cfg_int(w.get("height"), None, 240, 10000)  # None 表示按内容自动高度
    for k in ("x", "y", "mini_x", "mini_y"):
        w[k] = _cfg_int(w.get(k), None, -100000, 100000)
    n = cfg.get("ntfy")
    if not isinstance(n, dict):
        n = json.loads(json.dumps(d["ntfy"]))
        cfg["ntfy"] = n
    n["enabled"] = _cfg_bool(n.get("enabled"), False)
    if not isinstance(n.get("server"), str) or not n.get("server").strip():
        n["server"] = d["ntfy"]["server"]
    if not isinstance(n.get("topic"), str):
        n["topic"] = ""
    return cfg

# 同一次高亮指令可能同时收到多个浏览器扩展和页面脚本的上报：
# 等待/失败类低优先级状态不能覆盖已成功切页或高亮的结果；但目标页自己明确报出的
# not-found / ignored-path / ignored-old 必须能覆盖 extension-switched，桌面端和手机看板才能显示失败提示。
FOCUS_DIAG_PRIORITY = {
    "extension-wait": 10,
    "hidden-wait": 15,
    "extension-no-tab": 20,
    "extension-claim-failed": 20,
    "extension-switching": 35,
    "received": 40,
    "retrying": 45,
    "cross-tab-nav": 50,
    # 切页中途失败必须能覆盖同一次指令的 extension-switching，桌面端才能立即兜底新开标签；
    # 但仍低于其他浏览器真正切页成功（extension-switched）和目标页高亮结果。
    "extension-error": 55,
    "extension-switched": 60,
    "ignored-path": 70,
    "ignored-old": 70,
    "not-found": 80,
    "highlighted": 100,
}


def _focus_diag_ts(data):
    try:
        return int((data or {}).get("ts") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def _focus_diag_at(data):
    try:
        return int((data or {}).get("at") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def merge_focus_diag(cur, incoming):
    """按 ts 合并高亮诊断：新指令替换旧指令；同一指令保留高优先级状态，同级取较新上报。"""
    if not isinstance(incoming, dict) or not incoming:
        return dict(cur) if isinstance(cur, dict) else {}
    inc = dict(incoming)
    cur = dict(cur) if isinstance(cur, dict) else {}
    if not cur:
        return inc
    cur_ts, inc_ts = _focus_diag_ts(cur), _focus_diag_ts(inc)
    # 当前已有带 ts 的指令诊断时，缺少 ts 的迟到/兜底上报不能覆盖它
    if cur_ts > 0 and inc_ts <= 0:
        return cur
    # 迟到的旧指令上报不能覆盖当前指令
    if cur_ts and inc_ts and inc_ts < cur_ts:
        return cur
    if inc_ts > cur_ts:
        return inc
    cur_rank = FOCUS_DIAG_PRIORITY.get(str(cur.get("status") or ""), 0)
    inc_rank = FOCUS_DIAG_PRIORITY.get(str(inc.get("status") or ""), 0)
    if inc_rank > cur_rank:
        return inc
    if inc_rank < cur_rank:
        return cur
    if _focus_diag_at(inc) >= _focus_diag_at(cur):
        return inc
    return cur


def new_badge_ttl_ms(cfg):
    """新加入商品 NEW 标识保留时长（毫秒），默认 60 秒，可在设置页自定义。"""
    try:
        sec = float((cfg or {}).get("new_badge_sec", 60))
    except (TypeError, ValueError):
        sec = 60.0
    if not (sec > 0):
        sec = 60.0
    sec = max(1.0, min(86400.0, sec))
    return int(sec * 1000)


def enabled_monitor_types(cfg):
    """读取当前启用的监控分组；旧配置没有该字段时默认三类全开"""
    if not isinstance(cfg, dict):
        return set(MONITOR_TYPES)
    raw = cfg.get("monitor_types")
    if raw is None:
        return set(MONITOR_TYPES)
    if isinstance(raw, (int, float, str)):
        raw = [raw]
    out = set()
    try:
        for v in raw:
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            if n in MONITOR_TYPES:
                out.add(n)
    except TypeError:
        return set(MONITOR_TYPES)
    return out


def item_type_enabled(it, enabled=None):
    """缺省 type 的旧数据按外观/兼容放行；新数据严格按类型过滤"""
    tp = it.get("type") if isinstance(it, dict) else None
    if tp is None or str(tp).strip() == "":
        return True
    try:
        tp = int(tp)
    except (TypeError, ValueError):
        return True
    if enabled is None:
        return tp in MONITOR_TYPES
    return tp in enabled


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + "  " + str(msg)
    try:
        # 日志超过 1MB 轮转到 bridge.log.1，避免无限增长
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
            old = LOG_PATH + ".1"
            try:
                if os.path.exists(old):
                    os.remove(old)
            except OSError:
                pass
            try:
                os.replace(LOG_PATH, old)
            except OSError:
                pass
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user = json.load(f)
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception as e:  # 配置坏了就用默认值，不影响运行
            log(f"config.json 解析失败，使用默认配置: {e}")
    else:
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    ensure_board_token(cfg)
    normalize_config(cfg)
    return cfg


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, CONFIG_PATH)
    except OSError as e:
        log(f"保存配置失败: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def ensure_board_token(cfg):
    """确保每套安装有独立的手机看板标识，同一局域网多人使用时不互相混入/串地址"""
    tok = str(cfg.get("board_token") or "").strip()
    if len(tok) < 8:
        tok = secrets.token_hex(8)
        cfg["board_token"] = tok
        try:
            save_config(cfg)
        except Exception:
            pass
    return tok


def fmt_remain(ms):
    """把毫秒格式化为中文短描述，用于推送文案"""
    s = max(0, int(round(ms / 1000.0)))
    if s >= 3600:
        return f"{s // 3600}小时{s % 3600 // 60}分"
    if s >= 60:
        return f"{s // 60}分{s % 60}秒"
    return f"{s}秒"


def _item_iid(it):
    """商品快照条目的稳定 id：缺失时与 AlertEngine 原逻辑一致，用 名称#deadline 兜底。"""
    iid = str(it.get("id") or "")
    if iid:
        return iid
    name = it.get("name") or "未知商品"
    return name + "#" + str(_to_ms(it.get("deadline")) or "")


def _item_match_key(it):
    """API / DOM 双数据源识别同一商品：按 (类型, 名称, 价格) 匹配。"""
    name = " ".join(str(it.get("name") or "").split())
    price = it.get("price")
    if price is not None and not isinstance(price, bool):
        try:
            price = round(float(price), 2)
        except (TypeError, ValueError, OverflowError):
            price = None
    else:
        price = None
    return (_to_int(it.get("type"), 0), name, price)


class AlertEngine:
    """根据快照变化与倒计时阈值产生提醒事件。

    事件会进入 ui_queue（桌面组件消费）并尽力通过 ntfy 推送到手机。
    """

    def __init__(self, cfg, ui_queue):
        self.cfg = cfg
        self.ui_queue = ui_queue
        self.lock = threading.Lock()
        self.fired = set()          # "id:t600" / "id:start" / "sold:id" ...
        self.prev_state = {}        # id -> state
        self.prev_deadline = {}     # id -> deadline
        self.prev_ids = set()
        self.stage = {}             # id -> 当前所在阈值档位（秒），用于只在跨档时提醒一次
        self.login_ok = None
        self.browser_online = None
        self.flash_until = {}       # id -> epoch ms，开抢后桌面端闪烁到何时
        self.login_lost_until = 0
        self.baseline_done = False  # 首份快照只登记基线，不发「新公示」提醒
        self.prev_source = None
        self.disabled_ids = set()   # 已关闭监控种类对应的商品 id，重新勾选时避免补报旧提醒
        self.last_seen = {}         # id -> 最后一次出现在有效快照里的时间戳（毫秒），用于 TTL 清理
        self.dom_baselines = set()  # 已建立过基线的 DOM 关注分组（page.tab），首次进入某分组不误报整组「新公示」
        self.dom_seen_ids = {}      # 最近在 DOM 快照中出现过的 id -> 所属分组（DOM id 可能是数字，不靠前缀判断）
        self.dom_aliases = {}       # DOM id -> 匹配到的 API id，两套 id 共享 stage / fired / prev_state
        self.api_items = {}         # 最近一份完整 API 快照：api id -> 身份信息（type/name/price/deadline）
        self.item_info = {}         # 最近一次看到的条目身份信息（含 DOM id），用于跨数据源匹配
        self.dom_reset_tabs = set() # 状态已过期清理的 DOM 分组，下次进入时重新建立基线而不是整组报新

    # ---------- 推送 ----------
    def push_ntfy(self, title, message, priority=3, tags="bell"):
        n = self.cfg.get("ntfy") or {}
        if not n.get("enabled") or not n.get("topic"):
            return
        url = n.get("server", "https://ntfy.sh").rstrip("/") + "/" + n["topic"].strip("/")

        def _send():
            try:
                title_enc = "=?UTF-8?B?" + base64.b64encode(title.encode("utf-8")).decode() + "?="
                req = urllib.request.Request(
                    url, data=message.encode("utf-8"), method="POST",
                    headers={
                        "Title": title_enc,
                        "Priority": str(priority),
                        "Tags": tags,
                        "Content-Type": "text/plain; charset=utf-8",
                    },
                )
                urllib.request.urlopen(req, timeout=8).read()
            except Exception as e:
                log(f"ntfy 推送失败: {e}")

        threading.Thread(target=_send, daemon=True).start()

    def emit(self, kind, level, text, item=None, push=True, ntfy_priority=3, ntfy_tags="bell", tier=None):
        ev = {"kind": kind, "level": level, "text": text, "item": item, "ts": int(time.time() * 1000)}
        if tier is not None:
            ev["tier"] = tier
        self.ui_queue.put(ev)
        log(f"[ALERT][{kind}][{level}] {text}")
        if push:
            self.push_ntfy("万宝楼提醒 · " + level, text, ntfy_priority, ntfy_tags)

    def _migrate_alert_state(self, old_id, new_id):
        """把同一商品在另一套 id 下的提醒状态迁移到 canonical id，避免切换数据源后重复提醒。"""
        if old_id == new_id:
            return
        for d in (self.prev_state, self.prev_deadline, self.stage, self.flash_until):
            if old_id in d:
                val = d.pop(old_id)
                if new_id not in d:
                    d[new_id] = val
        if old_id in self.disabled_ids:
            self.disabled_ids.discard(old_id)
            self.disabled_ids.add(new_id)
        remapped = set()
        for k in self.fired:
            owner = _alert_fired_owner(k)
            if owner == old_id:
                remapped.add(new_id + k[len(old_id):])
            else:
                remapped.add(k)
        self.fired = remapped

    # ---------- 快照处理 ----------
    def on_snapshot(self, snap, now_ms):
        items = snap.get("items") or []
        login = snap.get("login") or {}
        with self.lock:
            # 登录态
            ok = bool(login.get("ok"))
            if self.login_ok is None:
                self.login_ok = ok
                if not ok:
                    # 首次就未登录也要进入 5 分钟重复提醒周期
                    self.login_lost_until = now_ms + 300000
                    self.emit("login", "登录失效", "万宝楼登录已失效，请到电脑浏览器重新登录！" + (login.get("msg") or ""),
                              push=True, ntfy_priority=5, ntfy_tags="rotating_light")
            elif ok != self.login_ok:
                self.login_ok = ok
                if ok:
                    self.login_lost_until = 0
                    self.emit("login_ok", "已登录", "万宝楼登录状态已恢复。", push=True, ntfy_priority=2, ntfy_tags="white_check_mark")
                else:
                    self.login_lost_until = now_ms + 300000
                    self.emit("login", "登录失效", "万宝楼登录已失效，请到电脑浏览器重新登录！" + (login.get("msg") or ""),
                              push=True, ntfy_priority=5, ntfy_tags="rotating_light")

            # 首份有效快照只做基线登记，不把已有公示商品当成「新增关注」；
            # 「未登录 / 接口失败且 DOM 也为空」的快照 source 为 none：跳过基线登记，避免登录恢复后全量误报新公示。
            # 数据源从 DOM 兜底切回接口（或反之）时只抑制一轮「新增关注」，不吞掉开抢 / 已售出事件。
            src = snap.get("source") or "api"
            if src != "none":
                first_snapshot = not self.baseline_done
                source_changed = (self.prev_source is not None and self.prev_source != src)
                page = snap.get("page") or {}
                dom_tab = str(page.get("tab") or "").strip() or "default"
                # DOM 兜底只覆盖当前关注分组，且 id 可能是 dom:名称#价格或页面数字 id，不一定与接口 id 相同；
                # 每个分组首次出现在 DOM 里时只建立基线，不把整组当成「新增关注」。
                dom_new_group = (src == "dom" and (dom_tab not in self.dom_baselines or dom_tab in self.dom_reset_tabs))
                suppress_new = first_snapshot or source_changed or dom_new_group
                seen = set()
                enabled_types = enabled_monitor_types(self.cfg)
                # API 与 DOM 是两套 id：按 (类型, 名称, 价格) 把当前 DOM 条目映射到同一件商品的 API id，
                # 让 prev_state / stage / fired 共享；纯 DOM 起步则先记 DOM id，等接口恢复时再迁移到 API id。
                if src == "api":
                    new_api_items = {}
                    for ait in items:
                        aid = _item_iid(ait)
                        new_api_items[aid] = {
                            "type": _to_int(ait.get("type"), 0), "name": ait.get("name") or "未知商品",
                            "price": ait.get("price"), "deadline": _to_ms(ait.get("deadline")),
                        }
                    # 冷启动 DOM -> API：把仍活跃的 DOM 侧提醒状态迁移到匹配的接口 id
                    dom_state_ids = set()
                    for d in (self.prev_state, self.prev_deadline, self.stage, self.flash_until):
                        for k in d:
                            if k in self.dom_seen_ids:
                                dom_state_ids.add(k)
                    for k in self.disabled_ids:
                        if k in self.dom_seen_ids:
                            dom_state_ids.add(k)
                    for k in self.fired:
                        owner = _alert_fired_owner(k)
                        if owner in self.dom_seen_ids:
                            dom_state_ids.add(owner)
                    dom_state_ids -= set(new_api_items)
                    dom_by_sig = {}
                    for did in dom_state_ids:
                        info = self.item_info.get(did)
                        if info:
                            dom_by_sig.setdefault(_item_match_key(info), []).append(did)
                    used_dom = set()
                    for ait in items:
                        aid = _item_iid(ait)
                        if aid in self.prev_state or aid in self.stage or aid in self.disabled_ids:
                            continue
                        cands = [did for did in dom_by_sig.get(_item_match_key(ait), []) if did not in used_dom]
                        if not cands:
                            continue
                        adl = _to_ms(ait.get("deadline"))
                        def _dom_dist(did):
                            ddl = self.prev_deadline.get(did)
                            return abs(ddl - adl) if (adl is not None and ddl is not None) else 10**18
                        did = min(cands, key=_dom_dist)
                        used_dom.add(did)
                        self._migrate_alert_state(did, aid)
                        self.dom_aliases[did] = aid
                    self.api_items = new_api_items
                elif src == "dom":
                    api_by_sig = {}
                    for aid, ainfo in self.api_items.items():
                        api_by_sig.setdefault(_item_match_key(ainfo), []).append(aid)
                    current_dids = {_item_iid(it) for it in items}
                    # 直接复用接口数字 id 的 DOM 条目先占住对应 canonical id，避免同签名其它条目抢走
                    used_api = {did for did in current_dids if did in self.api_items}
                    new_aliases = {}
                    # 1) 保留仍然存在且身份未变的旧别名（包括暂时切到其它分组、仍处于 TTL 内的 DOM 条目），
                    #    不能每轮重算，否则分组切回时旧别名丢失会重复倒计时或误报新公示。
                    for did, aid in self.dom_aliases.items():
                        if did not in self.last_seen:
                            continue
                        if did in self.api_items or aid not in self.api_items or aid in used_api:
                            continue
                        did_info = self.item_info.get(did)
                        if did in current_dids:
                            did_info = next((it for it in items if _item_iid(it) == did), did_info)
                        if not did_info or _item_match_key(did_info) != _item_match_key(self.api_items[aid]):
                            continue
                        new_aliases[did] = aid
                        used_api.add(aid)
                    # 2) 只有切换数据源后的 DOM 首帧、或某个分组重新建立基线的那一帧，才允许为首次出现的 DOM id
                    #    建立新别名。否则兜底期间新出现、与旧接口商品同名同价的新商品会继承旧 prev_state，
                    #    吞掉「新增关注」甚至连带继承旧开抢/已售出状态。
                    allow_new_alias = source_changed or dom_new_group
                    if allow_new_alias:
                        for dit in items:
                            did = _item_iid(dit)
                            if did in self.api_items or did in new_aliases:
                                continue
                            cands = [aid for aid in api_by_sig.get(_item_match_key(dit), []) if aid not in used_api]
                            if not cands:
                                continue
                            prev = self.dom_aliases.get(did)
                            if prev in cands:
                                chosen = prev
                            else:
                                ddl = _to_ms(dit.get("deadline"))
                                def _api_dist(aid):
                                    adl = _to_ms(self.api_items[aid].get("deadline"))
                                    return abs(adl - ddl) if (ddl is not None and adl is not None) else 10**18
                                chosen = min(cands, key=_api_dist)
                            new_aliases[did] = chosen
                            used_api.add(chosen)
                    self.dom_aliases = new_aliases
                for it in items:
                    name = it.get("name") or "未知商品"
                    price = it.get("price")
                    price_txt = f"¥{price:.2f}" if isinstance(price, (int, float)) else ""
                    deadline = _to_ms(it.get("deadline"))
                    iid = _item_iid(it)
                    state_iid = self.dom_aliases.get(iid, iid) if src == "dom" else iid
                    seen.add(iid)
                    self.last_seen[iid] = now_ms
                    self.item_info[iid] = {"type": _to_int(it.get("type"), 0), "name": name,
                                           "price": price, "deadline": deadline}
                    if src == "dom":
                        self.dom_seen_ids[iid] = dom_tab
                    if not item_type_enabled(it, enabled_types):
                        # 当前不监控该种类：清空它的提醒状态，避免取消勾选期间继续倒计时/开抢/售出提醒；
                        # 保留在 prev_ids 里，重新勾选时只建立基线，不误报「新公示」或补报过期事件
                        if state_iid not in self.disabled_ids:
                            self.disabled_ids.add(state_iid)
                            self.prev_state.pop(state_iid, None)
                            self.prev_deadline.pop(state_iid, None)
                            self.stage.pop(state_iid, None)
                            self.flash_until.pop(state_iid, None)
                            self.flash_until.pop(iid, None)
                            for k in [k for k in self.fired if _alert_fired_owner(k) == state_iid]:
                                self.fired.discard(k)
                        continue
                    self.disabled_ids.discard(state_iid)
                    state = _to_int(it.get("state"), 0)

                    prev_state = self.prev_state.get(state_iid)
                    prev_deadline = self.prev_deadline.get(state_iid)

                    # 截止时间变化超过 5 秒（真正的改价延长公示/重新锚定）才重置该商品已报过的倒计时档位；
                    # 与油猴端 5 秒锚点容差保持一致，避免正常抖动导致重复提醒。
                    # API 与 DOM 兜底的倒计时解析精度不同，同一商品切换数据源时可能相差几秒；
                    # 跨源时放宽容差，并保留接口侧锚点（接口恢复时改用接口锚点但不重置已报档位）。
                    if deadline and prev_deadline:
                        cross_source = source_changed or (src == "dom" and state_iid in self.api_items)
                        tol_ms = CROSS_SOURCE_DEADLINE_TOL_MS if cross_source else 5000
                        if abs(deadline - prev_deadline) > tol_ms:
                            for k in [k for k in self.fired if k.startswith(state_iid + ":t")]:
                                self.fired.discard(k)
                            self.stage.pop(state_iid, None)
                            self.prev_deadline[state_iid] = deadline
                        elif src == "api" and deadline != prev_deadline:
                            # 接口截止时间更权威：跨源小偏差时更新锚点，但不重置已报档位
                            self.prev_deadline[state_iid] = deadline
                    elif deadline and deadline != prev_deadline:
                        self.prev_deadline[state_iid] = deadline
                    self.prev_state[state_iid] = state

                    if prev_state is None:
                        # 新进入列表（首份快照/换数据源只登记，不提醒）
                        if not suppress_new and state_iid not in self.prev_ids and state in (2, 3) and self.cfg.get("new_item_alert"):
                            extra = f"，距开抢 {fmt_remain(deadline - now_ms)}" if deadline else ""
                            self.emit("new", "新公示", f"新增关注：{name} {price_txt}{extra}", item=dict(it, id=iid, deadline=deadline, state=state),
                                      ntfy_priority=2, ntfy_tags="inbox_tray")
                        continue

                    # 开抢 / 已售出判断不受数据源切换影响（suppress_new 只作用于上面的新公示分支）
                    if prev_state in (2, 3) and state == 5:
                        # 公示期结束，进入在售期 = 开抢
                        key = state_iid + ":start"
                        if key not in self.fired:
                            self.fired.add(key)
                            self.flash_until[state_iid] = now_ms + 60000
                            if iid != state_iid:
                                self.flash_until[iid] = now_ms + 60000
                            self.emit("start", "开抢", f"开抢！{name} {price_txt} 已进入在售期，快去万宝楼！",
                                      item=dict(it, id=iid, deadline=deadline, state=state), ntfy_priority=5, ntfy_tags="rotating_light")
                    elif prev_state != 6 and state == 6:
                        if self.cfg.get("sold_alert") and prev_state in (2, 3, 5):
                            self.emit("sold", "已售出", f"已被抢走：{name} {price_txt}", item=dict(it, id=iid, deadline=deadline, state=state),
                                      ntfy_priority=2, ntfy_tags="skull")
                # 按 last_seen + TTL 清理长期未再出现的商品状态，避免按历史 id 无限累积；
                # 不能按“本轮没出现”立即删除：DOM 兜底快照只含当前分组，
                # 立刻清理会清空接口侧商品状态，恢复后漏报开抢/已售出、重复倒计时提醒。
                # DOM 模式下只清理在 DOM 快照中出现过的 id（记录在 dom_seen_ids，不依赖 dom: 前缀，
                # 页面解析出的数字 id 也算），接口侧 id 的状态保留到接口恢复后按 TTL 清理。
                ttl = ALERT_STATE_TTL_MS
                stale = []
                for k, ts in self.last_seen.items():
                    if src == "dom" and k not in self.dom_seen_ids:
                        continue
                    if now_ms - ts > ttl:
                        stale.append(k)
                stale_canon = set()
                for k in stale:
                    self.last_seen.pop(k, None)
                    tab = self.dom_seen_ids.pop(k, None)
                    if tab:
                        self.dom_reset_tabs.add(tab)
                    if src == "dom":
                        aid = self.dom_aliases.get(k)
                        if aid:
                            stale_canon.add(aid)
                # 先移除已过期 DOM 条目的别名，再检查其 canonical 接口 id 是否仍有活跃 DOM 条目支撑
                self.dom_aliases = {k: v for k, v in self.dom_aliases.items() if k in self.last_seen}
                if src == "dom" and stale_canon:
                    dom_backed_apis = set()
                    for did in self.dom_seen_ids:
                        if did not in self.last_seen:
                            continue
                        if did in self.api_items:
                            dom_backed_apis.add(did)
                        aid = self.dom_aliases.get(did)
                        if aid:
                            dom_backed_apis.add(aid)
                    # DOM 兜底期间没有实时接口快照支撑：原 DOM 条目过期后，不能让 canonical 接口 id 的
                    # 旧 prev_state / stage / fired 无限保留，否则重进分组时会把陈旧变化补发成开抢/已售出。
                    for aid in stale_canon:
                        if aid in dom_backed_apis:
                            continue
                        self.last_seen.pop(aid, None)
                        self.dom_aliases = {k: v for k, v in self.dom_aliases.items() if v != aid}
                active = set(self.last_seen)
                self.dom_seen_ids = {k: v for k, v in self.dom_seen_ids.items() if k in active}
                self.item_info = {k: v for k, v in self.item_info.items() if k in active}
                self.dom_aliases = {k: v for k, v in self.dom_aliases.items() if k in active and v in active}
                for d in (self.prev_state, self.prev_deadline, self.stage, self.flash_until):
                    for k in list(d):
                        if k not in active:
                            d.pop(k, None)
                self.disabled_ids = {k for k in self.disabled_ids if k in active}
                self.fired = {k for k in self.fired if _alert_fired_owner(k) in active}
                self.prev_ids = active
                # 只有登录成功且拿到真实数据（接口成功，或 DOM 兜底非空）才建立基线
                if ok and (src == "api" or (src == "dom" and len(items) > 0)):
                    self.baseline_done = True
                    self.prev_source = src
                    if src == "dom":
                        self.dom_baselines.add(dom_tab)
                        self.dom_reset_tabs.discard(dom_tab)

        # 清理早就不在列表里的商品闪烁状态
        for k in list(self.flash_until):
            if self.flash_until[k] < now_ms:
                self.flash_until.pop(k, None)

    def tick(self, items, now_ms):
        """周期检查倒计时阈值。items 为桥里保存的规范化商品列表。"""
        with self.lock:
            if not self.login_ok:
                # 登录失效期间每 5 分钟再提醒一次
                if self.login_lost_until and now_ms > self.login_lost_until:
                    self.login_lost_until = now_ms + 300000
                    self.emit("login", "登录失效", "万宝楼登录仍处于失效状态，请尽快重新登录！",
                              push=True, ntfy_priority=5, ntfy_tags="rotating_light")
            thresholds = sorted(normalize_thresholds(self.cfg.get("thresholds_sec")))  # 升序：[10, 60, 600]
            enabled_types = enabled_monitor_types(self.cfg)
            for it in items:
                if not item_type_enabled(it, enabled_types):
                    continue
                raw_iid = str(it.get("id"))
                # DOM 条目若已别名到接口 id，则与接口共享 stage / fired，避免切换数据源时重复报同一档
                iid = raw_iid if raw_iid in self.api_items else self.dom_aliases.get(raw_iid, raw_iid)
                state = _to_int(it.get("state"), 0)
                deadline = _to_ms(it.get("deadline"))
                # 别名到接口 id 的条目：DOM 倒计时可能省略秒导致几分钟偏差，优先沿用已锚定的接口截止时间
                canon_dl = self.prev_deadline.get(iid)
                # 仅对 DOM 兜底中的条目沿用接口锚点；接口模式下以本轮接口快照的 deadline 为准
                dom_uses_api_anchor = (raw_iid != iid) or (self.prev_source == "dom" and raw_iid in self.api_items)
                if canon_dl and dom_uses_api_anchor:
                    if not deadline or abs(canon_dl - deadline) <= CROSS_SOURCE_DEADLINE_TOL_MS:
                        deadline = canon_dl
                if not deadline:
                    continue
                remain = deadline - now_ms
                name = it.get("name") or "未知商品"
                price = it.get("price")
                price_txt = f"¥{price:.2f}" if isinstance(price, (int, float)) else ""

                # 只有公示中(state 2/3)才做开抢倒计时提醒
                if state not in (2, 3):
                    continue
                skey = iid + ":start"
                if remain <= 0:
                    if skey not in self.fired:
                        self.fired.add(skey)
                        self.flash_until[iid] = now_ms + 60000
                        if raw_iid != iid:
                            self.flash_until[raw_iid] = now_ms + 60000
                        # 之前没报过的阈值不用补报了
                        for th in thresholds:
                            self.fired.add(f"{iid}:t{th}")
                        if remain > -30000:
                            self.emit("start", "开抢", f"开抢！{name} {price_txt} 的公示期已结束，快去万宝楼！",
                                      item=dict(it, id=raw_iid), ntfy_priority=5, ntfy_tags="rotating_light")
                    continue
                # 当前处在哪一档（能覆盖剩余时间的最小阈值）
                cur = None
                for th in thresholds:
                    if remain <= th * 1000:
                        cur = th
                        break
                if cur is None:
                    continue
                prev_th = self.stage.get(iid)
                key = f"{iid}:t{cur}"
                if prev_th != cur and key not in self.fired:
                    if remain >= cur * 1000 * 0.85:
                        label = f"{cur}秒" if cur < 60 else (f"{cur // 60}分钟" if cur % 60 == 0 else fmt_remain(cur * 1000))
                    else:
                        label = fmt_remain(remain)  # 首次看到时已在档位中途，按实际剩余报
                    self.fired.add(key)
                    self.emit("countdown", f"还有{label}", f"{name} {price_txt} 还有 {label} 开抢！",
                              item=dict(it, id=raw_iid), tier=cur,
                              ntfy_priority=4 if cur <= 60 else 3, ntfy_tags="alarm_clock")
                self.stage[iid] = cur

    def set_browser_online(self, online):
        with self.lock:
            if self.browser_online is None:
                # 首次收到快照之前不算"断开"，避免一启动就误报
                if online:
                    self.browser_online = True
                return
            if online != self.browser_online:
                self.browser_online = online
                if online:
                    self.emit("browser_ok", "已连接", "浏览器端脚本已重新连接。", ntfy_priority=2, ntfy_tags="white_check_mark")
                else:
                    self.emit("browser_lost", "监控中断", "浏览器端脚本已断开：请确认万宝楼的关注页仍开着。",
                              ntfy_priority=4, ntfy_tags="warning")


class Store:
    """保存最新快照并向各端输出统一状态"""

    def __init__(self, cfg, engine):
        self.cfg = cfg
        self.engine = engine
        self.lock = threading.Lock()
        self.snapshot = None
        self.snapshot_at = 0     # 收到快照的桥时间（ms）
        self.items = []          # 规范化后的商品
        self.login = {"ok": False, "msg": "尚未收到浏览器上报", "nickname": ""}
        self.page = {}
        self.version = 0
        self.diag = {}
        self.focus_req = None     # 主界面点选后要在浏览器里高亮的商品 {id,name,price,deadline,ts}
        self.focus_diag = {}      # 任意标签页（含副标签）上报的最近一次高亮处理结果
        self.baseline_ids = None  # API 数据源的关注商品集合（启动时不把已有商品标成新加入）
        self.new_at = {}          # 新加入关注列表的商品 id -> 最近一次加入时间（ms）
        self.dom_baselines = {}   # DOM 兜底：各分组上一份 DOM 快照的 id 集合；与 API 基线分开
        self.last_data_source = ""  # 最近一次有效数据源（api / dom），用于识别数据源切换
        self.extension_seen = {"at": 0, "version": "", "browser": ""}  # 最近一次收到浏览器扩展轮询的时间
        self.focus_claim = {"ts": 0, "clientId": ""}  # 多个浏览器扩展同时在线时，只让一个扩展处理同一次高亮
        self.last_focus_ts = 0  # 上一次下发高亮指令的毫秒时间戳，保证同一毫秒连续点击也严格递增
        self.tab_snapshot_seq = {}  # tabId -> 已接受的最大快照 seq，拒绝同一标签乱序/迟到的旧快照
        self.last_snapshot_tab = ""  # 最近一次接受快照的标签
        self.last_snapshot_client_ts = 0  # 最近一次接受快照的客户端时间戳，跨标签时辅助判旧

    def note_extension(self, version="", browser=""):
        with self.lock:
            self.extension_seen = {
                "at": int(time.time() * 1000),
                "version": str(version or "")[:32],
                "browser": str(browser or "")[:32],
            }

    def extension_connected(self, now=None):
        now = now if now is not None else int(time.time() * 1000)
        with self.lock:
            at = int(self.extension_seen.get("at") or 0)
            return at > 0 and (now - at) <= EXT_HEARTBEAT_TTL_MS

    def claim_focus(self, ts, client_id):
        """同一次高亮指令只允许一个浏览器扩展接管，并拒绝过期/旧指令抢走当前高亮。"""
        try:
            ts = int(ts or 0)
        except (TypeError, ValueError):
            ts = 0
        client_id = str(client_id or "")[:64]
        if ts <= 0 or not client_id:
            return False
        now = int(time.time() * 1000)
        with self.lock:
            cur = self.focus_req or {}
            cur_ts = int(cur.get("ts") or 0)
            # 必须是当前这条高亮指令且未过期；迟到的旧任务不能抢占新点击
            if not cur_ts or ts != cur_ts:
                return False
            if now - cur_ts > FOCUS_TTL_MS:
                return False
            last_ts = int(self.focus_claim.get("ts") or 0)
            if ts < last_ts:
                return False
            if last_ts == ts:
                return self.focus_claim.get("clientId") == client_id
            self.focus_claim = {"ts": ts, "clientId": client_id}
            return True

    def set_focus_diag(self, data):
        if not isinstance(data, dict):
            return
        keep = ("at", "status", "detail", "ts", "id", "name", "tabId", "scriptVersion", "source", "extVersion")
        incoming = {k: data.get(k) for k in keep if k in data}
        if not incoming:
            return
        with self.lock:
            self.focus_diag = merge_focus_diag(self.focus_diag, incoming)

    def set_focus(self, iid):
        """主界面点击某条商品时调用：记录待高亮商品，随下一次心跳下发给油猴脚本"""
        now = int(time.time() * 1000)
        with self.lock:
            # 同一毫秒内连续点击也必须生成更大的 ts，否则扩展/油猴按 ts 去重会吞掉最后一次点击
            if now <= self.last_focus_ts:
                now = self.last_focus_ts + 1
            self.last_focus_ts = now
            it = next((x for x in self.items if str(x.get("id")) == str(iid)), None)
            tp = (it or {}).get("type")
            try:
                tp = int(tp) if tp is not None else None
            except (TypeError, ValueError):
                tp = None
            # 同名同价多件商品（例如两个相同外观仅开抢时间差几秒）时，把点击项在同组里的排序位置一并下发，
            # 油猴按页面倒计时排序后取同一位置，避免页面倒计时与本地时钟有偏差时永远命中第一行。
            dup_index = 0
            dup_count = 1
            if it and it.get("state") in (2, 3) and it.get("deadline") is not None:
                def _same_dup(x):
                    xp = x.get("type")
                    try:
                        xp = int(xp) if xp is not None else None
                    except (TypeError, ValueError):
                        xp = None
                    return (x.get("name") == it.get("name")
                            and x.get("price") == it.get("price")
                            and xp == tp
                            and x.get("state") in (2, 3)
                            and x.get("deadline") is not None)
                sibs = [x for x in self.items if _same_dup(x)]
                if len(sibs) > 1:
                    sibs.sort(key=lambda x: (x.get("deadline") is None, x.get("deadline") or 0, str(x.get("id"))))
                    for _i, _x in enumerate(sibs):
                        if str(_x.get("id")) == str(iid):
                            dup_index = _i
                            break
                    dup_count = len(sibs)
            self.focus_req = {
                "id": str(iid),
                "name": (it or {}).get("name") or "",
                "price": (it or {}).get("price"),
                "deadline": (it or {}).get("deadline"),
                "stateText": (it or {}).get("stateText") or "",
                "type": tp,
                "typeName": MONITOR_TYPE_NAMES.get(tp, "") if tp is not None else "",
                "dupIndex": dup_index,
                "dupCount": dup_count,
                "ts": now,
            }

    def get_focus(self):
        with self.lock:
            f = dict(self.focus_req) if self.focus_req else None
        if f and int(time.time() * 1000) - int(f.get("ts") or 0) > FOCUS_TTL_MS:
            return None
        return f

    def update(self, snap):
        now = int(time.time() * 1000)
        # 接收三种关注分组（角色 2 / 外观 3 / 家园蓝图 4）；是否监控由配置决定，在 state() 和 AlertEngine 过滤
        src = snap.get("source") or "api"
        # 一次性完成全部字段规范化：Store 与 AlertEngine 必须拿到同一份规范数据，
        # 否则接口可能已经写入快照，后续提醒引擎却因原始字段类型异常抛出 400。
        normalized = []
        for raw in (snap.get("items") or []):
            if not isinstance(raw, dict):
                continue
            try:
                tp = int(raw.get("type")) if raw.get("type") is not None and str(raw.get("type")).strip() != "" else None
            except (TypeError, ValueError):
                tp = None
            if tp is None:
                # 兼容旧版数据（尤其旧 DOM 兜底没有 type）：按外观处理
                tp = 3
            if tp not in MONITOR_TYPES:
                continue
            it = dict(raw)
            it["type"] = tp
            it["id"] = str(it.get("id") or "")
            st = _to_int(it.get("state"), 0)
            it["state"] = st
            if not it.get("stateText"):
                it["stateText"] = FOLLOW_STATE.get(st, str(st))
            deadline = _to_ms(it.get("deadline"))
            if deadline is None and it.get("remainSec") is not None and st in (2, 3, 5):
                base_ts = _to_ms(snap.get("ts")) or now
                try:
                    rs = float(it.get("remainSec"))
                    if rs == rs and rs not in (float("inf"), float("-inf")):
                        deadline = int(base_ts + rs * 1000)
                except (TypeError, ValueError, OverflowError):
                    deadline = None
            it["deadline"] = deadline
            if not it["id"]:
                # 与 AlertEngine 的兜底 key 保持一致
                it["id"] = str(it.get("name") or "未知商品") + "#" + str(it["deadline"] or "")
            it.pop("remainSec", None)
            normalized.append(it)
        snap = dict(snap)
        snap["items"] = normalized
        items = normalized
        preserve_items = (src == "none" and len(items) == 0)
        with self.lock:
            # 快照顺序控制：同一标签必须严格按单调 seq 递增；跨标签（主标签切换/多开）再用客户端 ts 辅助判旧。
            # 乱序迟到的旧快照直接丢弃，既不覆盖 Store，也不进入提醒引擎，避免状态回退和重复“已售出”提醒。
            diag_obj = snap.get("diag") if isinstance(snap.get("diag"), dict) else {}
            tab_id = str(snap.get("tabId") or diag_obj.get("tabId") or "").strip()[:80]
            seq_raw = snap.get("seq")
            seq = 0 if seq_raw is None or isinstance(seq_raw, bool) else _to_int(seq_raw, 0)
            client_ts = _to_ms(snap.get("ts")) or 0
            stale = False
            if tab_id and seq > 0:
                prev_seq = int(self.tab_snapshot_seq.get(tab_id) or 0)
                if seq <= prev_seq:
                    stale = True
                elif (tab_id != self.last_snapshot_tab and client_ts and self.last_snapshot_client_ts
                      and client_ts < self.last_snapshot_client_ts):
                    stale = True
            elif client_ts and self.last_snapshot_client_ts and client_ts < self.last_snapshot_client_ts:
                stale = True
            if stale:
                return False
            if tab_id and seq > 0:
                self.tab_snapshot_seq[tab_id] = seq
                # 防止长期运行/频繁刷新累积过多已失效的标签记录（保留最近 32 个及当前标签）
                if len(self.tab_snapshot_seq) > 64:
                    keep = set(list(self.tab_snapshot_seq.keys())[-32:])
                    keep.add(tab_id)
                    self.tab_snapshot_seq = {k: v for k, v in self.tab_snapshot_seq.items() if k in keep}
            if tab_id:
                self.last_snapshot_tab = tab_id
            if client_ts > self.last_snapshot_client_ts:
                self.last_snapshot_client_ts = client_ts
            self.snapshot = snap
            self.snapshot_at = now
            if not preserve_items:
                self.items = items
            if src != "none":
                # API 与 DOM 兜底的 id 命名空间不同（API 是数字/商品编号，DOM 是 dom:名称#价格），
                # 必须使用两套基线，否则数据源切换时会把整张列表误标成 NEW。
                cur_ids = {it["id"] for it in items if it.get("id")}
                if src == "api":
                    api_switch = (self.baseline_ids is None or
                                  (self.last_data_source and self.last_data_source != "api"))
                    if api_switch:
                        # 首份 API 快照或从 DOM 切回 API：只重建基线，不判新增
                        self.baseline_ids = set(cur_ids)
                        self.new_at = {k: v for k, v in self.new_at.items() if k in cur_ids}
                    else:
                        for iid in self.baseline_ids - cur_ids:
                            self.new_at.pop(iid, None)
                        for iid in cur_ids - self.baseline_ids:
                            self.new_at[iid] = now
                        self.baseline_ids = set(cur_ids)
                    self.dom_baselines = {}
                else:
                    # DOM 兜底只包含当前一个分组，只能与同一分组的上一份 DOM 快照比较；
                    # 首次收到该分组 DOM 快照（含 API→DOM 切换后的第一份）只建立 DOM 基线，不判新增。
                    tab_key = str((snap.get("page") or {}).get("tab") or "")
                    prev_dom = self.dom_baselines.get(tab_key)
                    if prev_dom is None:
                        self.dom_baselines[tab_key] = set(cur_ids)
                    else:
                        for iid in prev_dom - cur_ids:
                            self.new_at.pop(iid, None)
                        for iid in cur_ids - prev_dom:
                            self.new_at[iid] = now
                        self.dom_baselines[tab_key] = set(cur_ids)
                self.last_data_source = src
                if self.new_at:
                    cut = now - 24 * 3600 * 1000
                    self.new_at = {k: v for k, v in self.new_at.items() if v >= cut}
            lg = snap.get("login") or {}
            self.login = {"ok": bool(lg.get("ok")), "msg": lg.get("msg") or "", "nickname": lg.get("nickname") or ""}
            self.page = snap.get("page") or {}
            self.diag = snap.get("diag") or {}
            self.version += 1
        try:
            self.engine.set_browser_online(True)
            self.engine.on_snapshot(snap, now)
        except Exception as e:
            # 快照已成功入 Store，提醒引擎异常不能再让 /api/snapshot 返回 400
            log(f"提醒引擎处理快照异常: {e}")
        return True

    def browser_connected(self, now=None):
        now = now or int(time.time() * 1000)
        return self.snapshot is not None and (now - self.snapshot_at) <= stale_after_ms(self.cfg)

    def state(self):
        now = int(time.time() * 1000)
        enabled = enabled_monitor_types(self.cfg)
        with self.lock:
            items = [dict(it) for it in self.items if item_type_enabled(it, enabled)]
            login = dict(self.login)
            page = dict(self.page)
            diag = dict(self.diag)
            focus_diag = dict(self.focus_diag) if isinstance(self.focus_diag, dict) else {}
            connected = self.snapshot is not None and (now - self.snapshot_at) <= stale_after_ms(self.cfg)
            version = self.version
            snapshot_at = self.snapshot_at
            ttl_new = new_badge_ttl_ms(self.cfg)
            new_at = dict(self.new_at)
            ext_seen = dict(self.extension_seen)
            ext_connected = bool(int(ext_seen.get("at") or 0) > 0 and
                                 (now - int(ext_seen.get("at") or 0)) <= EXT_HEARTBEAT_TTL_MS)
        # 副标签页也能通过 /api/focus-report 上报高亮结果；和主标签快照合并时沿用同一优先级规则，
        # 不能拿另一个浏览器/页面的等待或失败状态覆盖已成功的结果。
        snap_fd = diag.get("focusDiag")
        if isinstance(snap_fd, dict):
            focus_diag = merge_focus_diag(focus_diag, snap_fd)
        if focus_diag:
            diag["focusDiag"] = focus_diag
        script_ver = diag.get("scriptVersion") or focus_diag.get("scriptVersion") or ""
        if script_ver:
            diag["scriptVersion"] = script_ver
        for it in items:
            dl = it.get("deadline")
            it["remainMs"] = (dl - now) if dl else None
            t_new = new_at.get(str(it.get("id")))
            if t_new:
                it["newAt"] = t_new
                it["newRemainMs"] = max(0, ttl_new - (now - t_new))
        # 排序：公示中/在售中在前，按截止时间升序；已售出/下架在后
        def sort_key(it):
            st = it.get("state")
            active = st in (2, 3, 5)
            dl = it.get("deadline") or 0
            return (0 if active else 1, dl if active else -dl)

        items.sort(key=sort_key)
        visible_ids = {str(it.get("id")) for it in items}
        with self.engine.lock:
            flash = {k: v for k, v in self.engine.flash_until.items() if str(k) in visible_ids}
        return {
            "ok": True,
            "serverNow": now,
            "version": version,
            "browser": {"connected": connected, "lastSeen": snapshot_at, "page": page, "diag": diag},
            "focusDiag": focus_diag,
            "scriptVersion": script_ver or "",
            "minScriptVersion": MIN_USCRIPT_VERSION,
            "extension": {
                "connected": ext_connected,
                "version": str(ext_seen.get("version") or ""),
                "browser": str(ext_seen.get("browser") or ""),
            },
            "newBadgeTtlMs": ttl_new,
            "login": login,
            "items": items,
            "flash": flash,
            "thresholds": sorted(normalize_thresholds(self.cfg.get("thresholds_sec")), reverse=True),
            "staleAfter": normalize_stale_after(self.cfg.get("stale_after_sec")),
            "monitorTypes": sorted(enabled),
            "monitorTypeNames": {str(k): v for k, v in MONITOR_TYPE_NAMES.items()},
        }


# ------------------------- 手机看板页 -------------------------
MOBILE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0e1116">
<link rel="icon" type="image/png" sizes="32x32" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<title>万宝楼开抢看板</title>
<style>
  :root{--bg:#0e1116;--card:#171c25;--line:#232b38;--txt:#e8eef7;--muted:#8c99aa;
        --green:#35c97a;--yellow:#f1c40f;--orange:#ff9f43;--red:#ff5c5e;--accent:#2bc4d8;}
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html{overflow-x:clip;-webkit-text-size-adjust:100%}
  body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;font-size:16px;line-height:1.45;overflow-x:clip;padding:12px 12px 92px}
  ::selection{background:rgba(43,196,216,.28)}
  button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
  h1{font-size:18px;line-height:1.35;margin:4px 0 12px;display:flex;align-items:center;flex-wrap:wrap;gap:8px}
  .pill{font-size:12px;line-height:1.5;padding:2px 8px;border-radius:99px;background:var(--card);border:1px solid var(--line);color:var(--muted);font-weight:500;white-space:nowrap}
  .pill.new{background:transparent;border-color:transparent;color:var(--orange);font-weight:700;padding:2px 2px}
  .banner{display:none;padding:10px 12px;border-radius:10px;margin-bottom:12px;font-size:14px;line-height:1.55}
  .banner.err{display:block;background:#3a1416;border:1px solid #7a2326;color:#ffc2c3}
  .banner.warn{display:block;background:#3a2c10;border:1px solid #7a5a17;color:#ffe0a3}
  .banner.ok{display:block;background:#12301f;border:1px solid #1f6b43;color:#a9efc4}
  .item{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 13px;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;gap:12px}
  .item .main{flex:1;min-width:0}
  .item .name{font-size:16px;font-weight:600;line-height:1.35;word-break:break-word}
  .item .sub{font-size:13px;line-height:1.4;color:var(--muted);margin-top:4px;display:flex;flex-wrap:wrap;gap:2px 10px;font-variant-numeric:tabular-nums}
  .item .right{text-align:right;flex:none}
  .cd{font-family:ui-monospace,"SFMono-Regular",Consolas,monospace;font-size:22px;line-height:1.2;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
  .st{font-size:13px;line-height:1.35;margin-top:3px;white-space:nowrap;font-variant-numeric:tabular-nums}
  .s-ok{color:#d5deea}.s-yellow{color:var(--yellow)}.s-orange{color:var(--orange)}.s-red{color:var(--red)}
  .s-muted{color:var(--muted)}
  .item.urgent{border-color:var(--red);box-shadow:0 0 0 1px var(--red),0 0 18px rgba(255,92,94,.35);animation:pulse .6s infinite alternate}
  .item.soon{border-color:#6b5a17}
  @keyframes pulse{from{background:#2a1416}to{background:#3d1a1d}}
  @media (prefers-reduced-motion:reduce){.item.urgent{animation:none}}
  .sold-item{opacity:.68}
  .sold-item .name{font-size:15px;font-weight:500}
  .sold-item .cd{font-size:15px;font-weight:600;color:var(--muted)}
  .sold-head{font-size:12px;line-height:1.5;color:var(--muted);margin:16px 2px 8px;font-weight:500}
  .empty{color:var(--muted);text-align:center;padding:34px 0;font-size:15px}
  .bar{position:fixed;left:0;right:0;bottom:0;padding:12px 12px calc(12px + env(safe-area-inset-bottom));background:linear-gradient(transparent,var(--bg) 32%);display:flex;gap:10px}
  .btn{flex:1;min-height:46px;padding:11px 12px;border-radius:12px;border:1px solid var(--line);background:#1b2230;color:var(--txt);font-family:inherit;font-size:16px;font-weight:600;line-height:1.3;cursor:pointer}
  .btn.on{background:#0f3d46;border-color:var(--accent);color:#a9eef7}
  .foot{font-size:12px;color:var(--muted);text-align:center;margin-top:14px;line-height:1.65}
</style>
</head>
<body>
<h1>万宝楼开抢看板 <span class="pill" id="conn">连接中…</span></h1>
<div class="banner" id="banner"></div>
<div id="list"><div class="empty">正在读取桌面端数据…</div></div>
<div class="bar">
  <button class="btn" id="soundBtn" onclick="toggleSound()">开启声音提醒</button>
  <button class="btn" id="testBtn" onclick="testBeep()">试听</button>
</div>
<div class="foot">本页由你电脑上的监控小组件提供，手机与电脑需在同一 Wi‑Fi<br>不刷新也在持续倒计时，可添加到主屏幕当 App 使用</div>
<script>
var state=null, offset=0, soundOn=false, audioCtx=null, fired={}, urgentNow={};
var prevStates={}, seenBaseline=false, lastConn=null, lastLogin=null, knownTypes={};
var fatalMsg='', warnMsg='', pollStopped=false, backoffMs=0, retryTimer=null;
var FIRED_KEY='wbl_mon_fired_v1';
try{ fired=JSON.parse(localStorage.getItem(FIRED_KEY)||'{}')||{}; }catch(e){ fired={}; }
function saveFired(){ try{ localStorage.setItem(FIRED_KEY, JSON.stringify(fired)); }catch(e){} }
function pruneFired(){ var ks=Object.keys(fired); if(ks.length>400){ var keep={}; ks.slice(ks.length-200).forEach(function(k){keep[k]=1;}); fired=keep; } }
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function pad(n){return n<10?'0'+n:''+n}
function fmt(ms){ if(ms==null) return '--:--:--'; if(ms<0) ms=0;
  var s=Math.floor(ms/1000), h=Math.floor(s/3600), m=Math.floor(s%3600/60), ss=s%60;
  return (h>0? pad(h)+':':'')+pad(m)+':'+pad(ss); }
function fmtClock(deadline, now){
  if(!deadline) return '';
  var d=new Date(deadline), n=new Date(now);
  var hm=pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds());
  if(d.getFullYear()===n.getFullYear() && d.getMonth()===n.getMonth() && d.getDate()===n.getDate()) return hm;
  var t=new Date(now); t.setDate(t.getDate()+1);
  if(d.getFullYear()===t.getFullYear() && d.getMonth()===t.getMonth() && d.getDate()===t.getDate()) return '明天 '+hm;
  return pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '+pad(d.getHours())+':'+pad(d.getMinutes());
}
function toggleSound(){ soundOn=!soundOn;
  if(soundOn){ try{ audioCtx=audioCtx||new (window.AudioContext||window.webkitAudioContext)(); audioCtx.resume(); }catch(e){} }
  var b=document.getElementById('soundBtn'); b.className='btn'+(soundOn?' on':''); b.textContent=soundOn?'声音提醒已开启':'开启声音提醒';
  if(soundOn) testBeep();
}
function tone(freq,start,dur,vol){ if(!audioCtx) return; var o=audioCtx.createOscillator(),g=audioCtx.createGain();
  o.type='square'; o.frequency.value=freq; g.gain.value=vol||0.08; o.connect(g); g.connect(audioCtx.destination);
  o.start(audioCtx.currentTime+start); o.stop(audioCtx.currentTime+start+dur); }
function beep(kind){ if(!soundOn) return; try{ if(!audioCtx||audioCtx.state==='suspended'){ if(!audioCtx) return; audioCtx.resume(); }
  if(kind==='start'){ for(var i=0;i<8;i++){ tone(i%2?1200:880, i*0.16, 0.14, 0.12); } }
  else if(kind==='urgent'){ tone(1100,0,0.12,0.12); tone(1100,0.18,0.12,0.12); tone(1100,0.36,0.14,0.12); }
  else if(kind==='warn'){ tone(900,0,0.15,0.1); tone(900,0.2,0.15,0.1); }
  else if(kind==='error'){ tone(480,0,0.22,0.12); tone(360,0.25,0.26,0.12); }
  else if(kind==='sold'){ tone(600,0,0.14,0.1); tone(450,0.18,0.18,0.1); }
  else { tone(880,0,0.12,0.08); }
 }catch(e){} }
function testBeep(){ var was=soundOn; soundOn=true; beep('warn'); soundOn=was; }
function vibrate(ms){ try{ if(navigator.vibrate) navigator.vibrate(ms); }catch(e){} }
function startKey(it){ return it.id+':start'; }
function fireStartAlert(it){
  var sk=startKey(it);
  var nowMs=Date.now()+offset;
  var curDl=Number(it.deadline||0);
  var prev=fired[sk];
  if(prev && typeof prev==='object'){
    var prevDl=Number(prev.deadline||0), prevAt=Number(prev.at||0);
    // 同一商品在开抢后 60 秒内因刷新/重锚导致 deadline 抖动时不要重复响；
    // 只有新截止时间明显延后（>60 秒）且上一轮开抢已过去较久（>5 分钟）才重新布防
    var extended = curDl && prevDl && (curDl - prevDl) > 60000;
    var longAgo = prevAt && (nowMs - prevAt) > 300000;
    if(!(extended && longAgo)) return false;
  }
  // 旧版 fired[id+":start"]=1 等数字/布尔旧值没有时间信息：允许补响一次并升级成对象记录
  fired[sk]={deadline:curDl, at:nowMs};
  beep('start');
  vibrate([300,100,300,100,500]);
  return true;
}

function checkAlerts(active){
  var now=Date.now()+offset;
  var changed=false;
  var connected=!!(state.browser && state.browser.connected);
  active.forEach(function(it){
    if(!it.deadline) return;
    if(![2,3].includes(it.state)) return;
    var rem=it.deadline-now;
    (state.thresholds||[600,60,10]).forEach(function(th){
      var crossedAt=th*1000;
      var k=it.id+':t'+th+':'+it.deadline;
      if(fired[k]) return;
      if(rem<=crossedAt){
        fired[k]=1; changed=true;
        // 只对刚跨过 8 秒内的档位响铃；打开页面/刷新时已经过去的档位只静默记为已提醒
        if(connected && rem > crossedAt-8000){
          beep(th<=60?'urgent':'warn');
          vibrate(th<=60?[200,80,200]:180);
        }
      }
    });
    // 只对刚过期 60 秒内的公示补响开抢；断线旧数据或早已过期的缓存不误报
    if(connected && rem<=0 && rem>-60000 && fireStartAlert(it)) changed=true;
  });
  if(changed){ pruneFired(); saveFired(); }
}

function verNum(v){
  var s=String(v==null?'':v).trim();
  if(!s) return null;
  var p=s.split('.').slice(0,3).map(function(x){ var n=parseInt(x,10); return isFinite(n)?n:0; });
  while(p.length<3) p.push(0);
  return p[0]*10000+p[1]*100+p[2];
}
function scriptOutdated(){
  var cur=verNum(state.scriptVersion), need=verNum(state.minScriptVersion);
  if(cur===null) return true;
  if(need===null) return false;
  return cur<need;
}
function render(){
  var b=document.getElementById('banner');
  if(fatalMsg){
    b.className='banner err'; b.textContent=fatalMsg;
    document.getElementById('conn').textContent='地址已失效';
    return;
  }
  if(!state) return;
  var now=Date.now()+offset;
  b.className='banner';
  var connected=!!(state.browser && state.browser.connected);
  var lastSeen=(state.browser && state.browser.lastSeen)||0;
  var staleSec=state.staleAfter||90;
  var fd=state.focusDiag||{};
  var focusFailed = fd && fd.ts && ['not-found','ignored-path','ignored-old'].indexOf(fd.status)>=0 && (now - (fd.at||0) <= 12000);
  if(state.browser && !connected){
    b.className='banner warn';
    b.textContent = lastSeen ? ('⚠ 浏览器端脚本未上报：请确认电脑上的万宝楼关注页仍开着（已超过 '+staleSec+' 秒无数据）')
                            : '⚠ 尚未收到浏览器上报：请在电脑上打开万宝楼关注页并启用油猴脚本';
  }
  else if(state.login && !state.login.ok){ b.className='banner err'; b.textContent='⚠ 万宝楼登录已失效，请到电脑浏览器重新登录后再抢！'+(state.login.msg?('（'+state.login.msg+'）'):''); }
  else if(state.browser && state.browser.diag && state.browser.diag.stale){ b.className='banner warn'; b.textContent='⚠ 接口数据暂时没有更新（'+(Math.round((state.browser.diag.dataAgeMs||0)/1000))+' 秒），倒计时按上次锚点估算，请检查网络或万宝楼页面'; }
  else if(state.login && state.login.ok && state.browser && state.browser.diag && (state.browser.diag.source === 'none' || (state.browser.diag.source == null && state.browser.diag.hasApiData === false && !(Number(state.browser.diag.domCount) > 0)))){ b.className='banner warn'; b.textContent='⚠ 接口读取失败，页面也未识别到关注列表：请刷新电脑上的万宝楼关注页或检查网络'; }
  else if(connected && focusFailed){ b.className='banner warn'; b.textContent='⚠ 没找到电脑上刚点击的商品行：请刷新电脑上的万宝楼关注页，或确认当前在对应关注分组'; }
  else if(connected && state.login && state.login.ok && scriptOutdated()){ b.className='banner warn'; b.textContent='⚠ 电脑浏览器油猴脚本版本过旧（当前 '+(state.scriptVersion||'未知')+'，需 '+(state.minScriptVersion||'最新版')+'）：请更新脚本并刷新关注页，否则点击高亮可能失效'; }
  if(warnMsg){ b.className='banner err'; b.textContent=warnMsg; }
  document.getElementById('conn').textContent = warnMsg ? '正在重试…' : (connected ? ('已连接，'+(state.login&&state.login.ok?'已登录':'未登录')) : '浏览器未连接');

  // 状态迁移提醒：新公示 / 开抢 / 被抢走 / 登录失效 / 浏览器断开（首份有效数据只建立基线，不误报）
  var itemsNow=state.items||[];
  (state.monitorTypes && state.monitorTypes.length ? state.monitorTypes : [2,3,4]).forEach(function(tp){ knownTypes[String(tp)]=1; });
  var curStates={};
  var alertChanged=false;
  var newItemInfo=false;
  itemsNow.forEach(function(it){
    var tpKey=(it && it.type!=null)?String(it.type):'3';
    var firstType=!knownTypes[tpKey];
    knownTypes[tpKey]=1;
    curStates[it.id]=it.state;
    if(seenBaseline && !firstType && prevStates[it.id]===undefined && [2,3].includes(it.state)){
      newItemInfo=true;
    }
    // 开抢提醒：公示中→在售中；或页面/网络刚恢复时首次看到仍处于闪动提示窗口内的在售商品
    var becameStart=[2,3].includes(prevStates[it.id]) && it.state===5;
    var flashStart=it.state===5 && state.flash && state.flash[it.id] > now;
    if((becameStart || flashStart) && fireStartAlert(it)) alertChanged=true;
    if(seenBaseline && !firstType && [2,3,5].includes(prevStates[it.id]) && it.state===6){
      beep('sold'); vibrate([200,80,200]);
    }
  });
  if(newItemInfo){ beep('info'); vibrate(180); }
  if(alertChanged){ pruneFired(); saveFired(); }
  if(seenBaseline){
    if(lastConn===true && !connected){ beep('warn'); vibrate(300); }
    if(lastLogin===true && !(state.login&&state.login.ok)){ beep('error'); vibrate([300,100,300]); }
  }
  // 只有已连接且已登录，或已有商品列表的首帧才建立基线；
  // 浏览器未上报 / 未登录的空列表不算基线，避免首份有效数据到达时误响「新公示」
  if ((connected && state.login && state.login.ok) || itemsNow.length > 0){
    prevStates=curStates; seenBaseline=true;
  }
  lastConn=connected; lastLogin=!!(state.login&&state.login.ok);

  var active=[], others=[];
  (state.items||[]).forEach(function(it){ ([2,3,5].includes(it.state)?active:others).push(it); });
  var html='';
  if(!active.length && !others.length){ html='<div class="empty">关注列表里还没有商品</div>'; }
  var flashing={};
  Object.keys(state.flash||{}).forEach(function(k){ if(state.flash[k]>now) flashing[k]=1; });
  active.forEach(function(it){
    var rem=it.deadline? it.deadline-now : null;
    var cls='s-ok', rowCls='';
    if(it.state===5){ rowCls=' urgent'; cls='s-red'; }
    else if(rem!=null && rem<=0){ rowCls=' urgent'; cls='s-red'; }
    else if(rem!=null && rem<=10000){ rowCls=' urgent'; cls='s-red'; }
    else if(rem!=null && rem<=60000){ cls='s-orange'; rowCls=' soon'; }
    else if(rem!=null && rem<=600000){ cls='s-yellow'; }
    if(flashing[it.id]) rowCls=' urgent';
    var cd = it.state===5 ? '在售中' : (rem!=null ? (rem<=0 ? '开抢！' : fmt(rem)) : '--:--:--');
    var stTxt = it.state===5 ? '可购买' : (it.deadline ? fmtClock(it.deadline, now)+' 开抢' : (it.stateText||'公示中'));
    var subHtml = (it.price!=null?('<span>¥'+Number(it.price).toFixed(2)+'</span>'):'')
                + (it.avg30!=null?('<span>30天均价 ¥'+Number(it.avg30).toFixed(2)+'</span>'):'');
    html += '<div class="item'+rowCls+'"><div class="main"><div class="name">'+esc(it.name)+(it.newRemainMs>0?' <span class="pill new">NEW</span>':'')+(it.pinned?' <span class="pill">置顶</span>':'')+'</div>'+
            '<div class="sub">'+subHtml+'</div></div>'+
            '<div class="right"><div class="cd '+cls+'">'+cd+'</div><div class="st '+cls+'">'+esc(stTxt)+'</div></div></div>';
  });
  if(others.length){
    html += '<div class="sold-head">已结束 / 已售出（'+others.length+'）</div>';
    others.forEach(function(it){
      html += '<div class="item sold-item"><div class="main"><div class="name">'+esc(it.name)+'</div><div class="sub">'+(it.price!=null?('<span>¥'+Number(it.price).toFixed(2)+'</span>'):'')+'</div></div>'+
              '<div class="right"><div class="cd">'+(it.stateText||'已结束')+'</div></div></div>';
    });
  }
  document.getElementById('list').innerHTML=html;
  checkAlerts(active);
}

function stopBoard(msg){
  pollStopped=true;
  fatalMsg=msg;
  warnMsg='';
  state=null;
  if(retryTimer){ clearTimeout(retryTimer); retryTimer=null; }
  var b=document.getElementById('banner'); b.className='banner err'; b.textContent=msg;
  document.getElementById('conn').textContent='地址已失效';
  document.getElementById('list').innerHTML='<div class="empty">看板地址已失效，请在电脑端重新复制最新地址</div>';
}
function scheduleNext(delay){
  if(pollStopped) return;
  if(retryTimer){ clearTimeout(retryTimer); }
  retryTimer=setTimeout(poll, delay);
}
function retryLater(msg, status){
  if(pollStopped) return;
  var base = status===429 ? 10000 : 3000;
  backoffMs = backoffMs ? Math.min(backoffMs * 2, 60000) : base;
  warnMsg=msg;
  var b=document.getElementById('banner'); b.className='banner err'; b.textContent=msg;
  document.getElementById('conn').textContent='重试中…';
  scheduleNext(backoffMs);
}
function poll(){
  if(pollStopped) return;
  // 请求加 8 秒超时，避免连接卡死时页面永远停在“连接中”
  var ctl=null, reqTimer=null;
  if(window.AbortController){
    ctl=new window.AbortController();
    reqTimer=setTimeout(function(){ try{ ctl.abort(); }catch(e){} }, 8000);
  }
  function clearReqTimer(){ if(reqTimer){ clearTimeout(reqTimer); reqTimer=null; } }
  var req = fetch('api/state',{cache:'no-store', signal:ctl?ctl.signal:undefined}).then(function(r){
    if(r.status===403 || r.status===404){
      stopBoard('✖ 看板地址已失效或看板已关闭：请在电脑端重新复制「手机看板」地址后再打开');
      return;
    }
    if(r.status===429){
      retryLater('✖ 访问过于频繁，正在退避重试；若持续失败请在电脑端重新复制「手机看板」地址', 429);
      return;
    }
    if(r.status>=500){
      retryLater('✖ 电脑端看板服务暂时异常，正在自动重试…', 500);
      return;
    }
    if(!r.ok){
      stopBoard('✖ 看板地址已失效或看板已关闭：请在电脑端重新复制「手机看板」地址后再打开');
      return;
    }
    // JSON 解析失败（例如返回了错误页/坏数据）单独处理，不能被外层 catch 当成断网无限重试
    return r.json().then(function(d){
      if(!d || typeof d.serverNow!=='number'){ stopBoard('✖ 看板地址已失效：请在电脑端重新复制「手机看板」地址后再打开'); return; }
      backoffMs=0; warnMsg='';
      offset=d.serverNow-Date.now(); d.staleAfter=d.staleAfter||90;
      window.__offline=false; state=d; render();
      scheduleNext(700);
    }, function(){
      stopBoard('✖ 看板返回数据异常：请在电脑端重新复制「手机看板」地址后再打开');
    });
  }).catch(function(e){
    if(pollStopped) return;
    backoffMs = backoffMs ? Math.min(backoffMs * 2, 60000) : 2000;
    warnMsg='✖ 与电脑端监控小组件连接断开（手机与电脑需在同一 Wi‑Fi，且电脑未休眠）';
    var b=document.getElementById('banner'); b.className='banner err'; b.textContent=warnMsg;
    document.getElementById('conn').textContent='已断开，重试中…';
    scheduleNext(backoffMs);
  });
  req.then(clearReqTimer, clearReqTimer);
}
poll();
setInterval(function(){ if(state) render(); }, 250);
</script>
</body>
</html>
"""


BOARD_OFF_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/png" sizes="32x32" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAVZklEQVR42u2be7BfVZXnP2vtfR6/+7v35v1GOgS1QYmoVxSCmkRAaBGbtjs0ajeIVV1Y3dNTY9f0MNXjEHCs6ZqZsp1XtaPdpSLYhYna2NpTPJQQBxEhAYbmIXRMIJDnvXncx+91ztl7zR/nd5PQJCEBpKwedtWpX343dX5nf7/ruddaB15fr6/X1+vr/+Mlr/UDDQQDbjjKs2/AEBCwfzYMmyG2Dmcb8GbToOU4V/+etXhbhzt8zy9n+V8a8HU4ABECSJgGbpsWDLC7GsbacyniIGYpSolzLSwfY+mScdHHWphV0zpjhrIekSsIv/ImYOtw9Ub70tywcC4Hx99Nr3c+assxOwNjEZABDkExIhAQCow9qDyNyKOI+ylDs+6Ti0f31lZhR/z+rxgBtg7HGqKImNm3HN//5AX0elcS7RI8i8iACFRwaPvWv6Z3IQZOwAHOoAAqGUX1TnyyjnTlHfKhO3qvJhHyqji1dahcIcHsW47brvldYvEvkHgeKdCbBixV/TwTjmrX0+7BDMGIYmAOj5ABJWA8hPgvMfPKW2T1N7q2zvqkv3yn+YoIsDU4+TYBU2xd4wOk5Q04ex8GdDGEgOGQQ5KO/VsdYi/eRv2ncOiPNh0QJGIouQlOoJRNSHaDXN76e8Swu83LaqrXlADbgJfVUtlt5w0RH/kchH9FatDpgxQUE+uDdniDxMCkVu0gFUJ1iBrDo+ZJAe1LvJKaEDNFkJoIgxzFgEr/muqUP5MrfjFqG14eCfKKwP9gwZmUB2+iwTm0sL6VOwxDJKLmSA0KAdyz+MbDZM2nyWZupzFrjHzGJK5ZYB1Pa3yI8sAc2gdOpWi/iar9DmK1jNyEQqAiAoKIYBYRg6YoXXkcnXGNfGTPg2bmRU6OBHnZ4L83+wNI+5t4WUiHgJijzmIC4MgMejJOOngns5bewannPcG8t0yRLqlgd057ykOpVEEgGj4P+OFAOrcHE8qexwZ55idvZt/WiygmLiGLcykEogQw199ORYYn2DixcY1cfuBvT1YT5GWB/+6cD5N0bkWkSWEBkVrqYOSmFNomG76VN6xYz1vXbKc4mDK1q0nspoTgkUT6ngCCvXAPVkWwSDpY0FzYIp3X4anvLOa5ey+nve/3SW0GXSImUpsFAYdDqIjZNfKb+2+xL1si11K+qgQcVvt5F0LnNqBJSURRohgKpCaE7F5OPfcLLL/qaSa2DNEeb6Li8YkQzAGKoBD78U4Fp0aIAkQsBlDDxUBVGtEq0hkdZp9xkCdvXsa2+z6Dti+grL0DKoIR+xlFoMo+Lr+5b71tiCekCXLiyY0E++Hpb6E7dg/KPEoighIxPAIWacz/77z3j79OJQkHnp1J3hBCdCQ+JeIJQRF1OFViqTUBgBPDzECMYIbGgLkKYiDGEkekCpGheRP44S4//cIaWrv/NWY5Qfr7sIgXQWghMy6SD22/3za838vqjdUrIqDOxdcpP/tqk7FNd5PFkdrm+87OI0CH4dP+Hedfdwej/zAPKzN84oiaIDEhWnIYuDliXxMAkiQSSyWIgRlGRLWCGDEq1Kr6k4KqDGhSMnf5Hh74ryvY99R/Qmz2IWFAIBVHaf/IrFPey4rfGoMb7Xh5gr6k+O/BiVwZ2P/I52jqCF2tUOcQjTgV1LWZfeafcv6f3sWOhxajmpEkCUaOkmPaQLWBMYDF+lIGUNegag+x9cdrgNmoNeq/M4BaE5P6u2kDswamDZIsRTRhzwOLefcf/oz5I/8S3D4SVXARnKPQiqZ7E/v3fBFuMFjpjgdPX0L6TlZLZXeeuhLiH9Glh2pEtQCNqJYMLbue9/zJRnZuWkySeYwckwFMm1TWBAZQzVFpgDTrKw6SzUjY8dCv091+McXkcsQlwCBIk2jNGjwDNTHaQK1BZQ00NtBGws7HFjHye48x963XgbZwYqgUqBht6ZLwcX609HKRH1dmK/3L04D1a7Bt1+eEYi3qBLSHuBJxPVQd+fy/ZMUf38meTYvIm1pLnJzYl75KX/JWf4Y4iEqTIE0ohnnuwQuRCJ2x1VTFbEwOA6/JamBafzdpIOSYZig5SeLY++gC3vWHDzB0yn9G1BBXoK5AXQlSUpSftScvG4JV8VjH6mMSYJtGErniO4F/vOUjCOeC24+6CufaiKQkQz/knE99g7Gn5pK4hNgHL5ZhkhElA+tv2ppgzVrtq0EGZilP3zVCd3IZPRfR3mJaO1egqRLiIOIaWBxArAFxAMip+r9vIUc0q6+GY8/D8znn039HNvM2VFPEdVAtwR9A5Sx2PPpxkc9FNo/4k9OAkeuibfv3ORKuQn0HdT3wXcRFNN3NkpEvEaoMCzlREtQyNKS15K1Rg5dadWEAkQZWNcmanoPbF/HsT1b1XZMQzCjGzqc4+GskqceqQUzq+8waiOZ9H5FjkmOSoVaToD6lN9pk6Xv/GpdtQ52B7/Y1YYJon7D7Lx5m67KjaoEeM+bLlYFnbj0X5CzU7UddD+/aOBUGZv4tp39gG92Dw/jEYZISSTHXlxJ5LXnJ+j6hQQxNXJZRtGbw6K0XE9rNOmVGCAhCytS2D1J05qJJCqF2hCYNpK9JQo7TFIn955EieDqTQyw5dy9D89fj1HCuFpi6A6ieTm/rarni24F7cCemAatGxCwo2IW103Mt1HVRF9D0eZa8605ao0NI4oikyPRl04DrT4l98LGJSzOq7iCbvnYJrd2LiG76EFTvojKD3lzGn76E2JuNTxOIzb4JNTByAjnBGgRpoJIh1ESIOlp7hlly7gZctgV1EXUdxHUQ7VLZRbYhelatPFET2BTYfNlskLejbj/ieohvY87IZt3L/LeNUrabdYwPNfha8tNk1FpAH7xPEkIxyOavX8DUzoWYnwZvYIGIISKUGHTncPDnF1D1ZqE+AWsAOfQ1QCTDkRItw0KKuJSoCWW7wYI3j5PP/nEtKNfGuS7q9+HcmTQvXgT3hH9qBvri0LfGibhIsevXUTeI+gnUd3Cui0vGmbHkQapOgohHNEHwmCSIJJhliGSI1ZeF/DD4m1YyuWMB5g2JNXiHMOAcXgSLNSmlGNadzf4nVxOKGahPiNZApHauZtlhojVBosc7TyKeqckB5p7+IJqMob6oNcBPgmT09p4loi/KC16sAffsnWbodFQD4qZwro36kiTbzuw3Pk/RGeinwR5xHqLHLEHVY33bjCHHNRyxbPDQN95P67n5kBhiQuwbDowzVfwJZbWLgUSIMSImVGLQncX+J1cSimF8KlisVV4kATwiDicOk6ROs8URJxrMXraXpPELnC/xSQuvLdQVYMvMorB5Sl7aCdqXEmAh4idwSRtN2qiryAa3MGNOD4sZURIkeEQSROuNWUyxKkdIGZgVaY3NYvPXVzL13Dwss345LJKKYjaBZ41csOWLdNsfJdgoDV/n9NMkWGcW+x5fRW98Pi6z+vdjXmuBZVSWIZYgVpMQNcE1A+nQFtAKfAd8B/UHUZ3Pc3+RMzloR5qBvijvX7UKfr4lBxnG6QSiHcS3EG3jh3dgzpDS4VQQp2AOi54YanPIhgPqHVvuOouHv/pBWrvmQR88EklEgQkK+ahcwV32v9+Yydm3308nXEq0UXJVQoxgQoUROzPZ9/hFjP/i7ZgkuCzUZmf188ATxSFanzESIJ+5E5dO4H0bn7RRNw46jG3OWfVH9hIa8FZjeDxD1aPJBC5t4VwHlx0kn7WPUGWE6SOtOKIqPjfyOQWaCM898EYe/MqHeWbDCspu45DaQw1emKDHR+Vj4Ue2AS8f2tKzDSu9LP/Bg3TjpZiNkjsl9kmIYlhMaO84h30PX8bk9jOI4kgaPdRHRAQxhzPBidAqc7JZB/DpwToS+DbOT+FcYHJiCNYYrJVjNEbWCqwx9n+zgbgezhmiDixFkoJ8oEWv63GHzvaO2M2ZOjCPfU+fwb4t76AzdioWwfrAzQQTIxMl2gQdOwy+f16X1RuraRLsHy65lMT9PQ2dR7sytB8qKzO0M4/JrR9iasfbSec8wsCsJ/CDe/C+SwwOnCDR0RhuM+5bmNXnA9FArCqqkNcp/hPHIuCJun5b4VDXwlyJw4OvkERJ8pJEhTJCjA6fGQe3zmXr3WsIo8sICjExxKjBS13r9RhmYwT/CflY7wXgD53LV2+szFZ6kdsftEcuuozcfxsvSyhDHSKxusZsQNZdTNyxmAP738SMN34LN/MAOEVUCJWSJiVJMkmpDqm6mAXwEXV6InmAkAPq2qi2UN+qnaBvYUmgqhSJQqqGlZ7Zp+/h7N+7mQXv+z46OIELUv+sgAioRDJVCvd5+e3WXfZlkmNVakQ2VrZpJJG33/Uz2uV1JCJ1jaDfQTEDH4XgJklP/R7z33ELzZljWPR1jhcFHwXUkLRN4tpI0kHTFt5P9U94LxUF7hHcYAVJiyRpQdomSVo436vLWP37gtT/jlFJGiVnfHgTZ39iPdmcUVwl9elMAFFKMXI+Y99pnCvXUtraY0Sftai8a3Npj1x0Ft4+S1EZZgIRolkNLjnInOXfYeabH6krSLHW4mACKv3OgqK+QJMWSdYC3wZtUUoF84Q1xyXgacHlJYlMgW+Tpi3EtdGkgwSt2xZae1Kd7m4EoT3aZGjBBMs/djvZvH1oVWuCqhDUyN1S1P8vW4eTG4nGMdrjABL/gmF/JkXVd4QGGgRLJpjzttvJZ+2nnBo4vIfpwmq0WreC4n0Xl7UR7ZC6FppNkeUFPC3wFjsOAZvBpwWaTyJpG/E1eK8dQHFqRzUi9ZGi7WkMdXjnJ35Ec+E+XKybfKpQqqGas+voHWmjrvjXfFYDdMoIVkteI7iBCea9427SoUlCL0F8hVpdQ6w1ob7X+UgsHbgeXls43yKmbZJ0ktmDHdh5PBPoM9MerFA3jtcW0bfxSQtLusSgZBrqup2FfiOkvkwCQsBppFXA3lIwrbVSpNYE0ciiPsjjdvNCwKJioW6YViU8vztQxQKnkWh9h0AEMwIRV9sJqBFQvOugvo0mLXJt4ZkkHezBLqtLZUcl4Mb6P3oxkuQTqLRJXAtNW7isAyZ0++VriFiIIAGTQAxG2uxxcDTjnpsvYmzXbEYjGIIq/YrNidXgQ4QQ+tpQCjvHYHzPLB69/QI6EwlZ3iVOF1Al9Mt09XcjQingO1jWIfoOMe9gjXHKNJzYafDswYAOT+KSDpZ0cGmHxLeookG0PvCaeaGCYDSaHQ7uHuD/3HoZ1fgsGg0jGByswMRInCAuZdnIS3dyY8hRE6rKGD1Qa0DWNOLUHB6981KmxnOSI0mIVX8II0JhuGho2iZNWrisjUmHLJsgDhqPL5Ij3Y++MAxh8JTxDBCyDq7ZopF3QDv4RhulhEIwV2GxRF1FrIxksMX+XQPcv/4KbHIuaRZJVWg4CGJMBaUg4PV6edfm0tb22xkvrM/boehg9j/pFpGJSUdVGXkGqRNcHpHOAp66+3doHchI8hYx1OZnMWBUEAVLAi5vI0kXrx3ytEX0HcKw8dZdLyiTHy0M1moyd6AguhaldJGsC75DNtgCDTgNqAVCF9LhNuM7B9n87WtgagE+qw87qYJTo+kg1chYdZVcsutvbC0qNx5qk78wD7iRaGtROfeBmxmb+hRq0EjBOSPxkDhF07qGuG3jJ+kdaJA3pwgFmAZUQ91EzVv4tA0DHZJmh9howdwuPA8ciMdtjJiZwA0Je0nJs4zx0ZyhgZQgOc5lFNUAVjZxPmdocWDHY6fx+PevI7TfQKURTBGhPu8LeIl05Sq5Yu/fHC0DPHYbjsruWH41Df0awWqvo3p4XiAVxdJnOfW8/8KMJc9QTCgx9vB+Cg0dgutR0WWILgd6PZKsx/j+kjf9j+JIDTgKASjPrEyJ8zMaC1OqIiVtZMQ0w0mKpikD8w2xBo9/70J2P/5pKOZTuReC9wJOIm27Sn7nxMG/iIS7l19N7r9GFAgGKtOjJJEEhWQPM0/9EotH7iZql7INsVcSrEA7XQrpMVN6jE6VaK/H0psKOTyocbzWmANxWOy5/kBTCt+cwdj/ncezP3s3+569krL1PkSgkrq4WWeuhldDiRTxavnIyYM/TMJKL6s3VrZx5Goa8lWCQRBBpe4LR4ykP1mYDPyYxvxvMWPpJvLT9jLz3IOwsISFXREfOMY40Ys14O/mvhMvFyHaANdCnUedBxmGsIyyfCcaluIMelJPNsn0SJgYTgwvSpdPymU7bzoSvNkRyc7JknDvOX9AU75CYbEmYZrwfoc413qqJMozOH0IcVsJTKJSUvUqvDaIsSKwQd5z30+Peho0EEK5FU23ovEzzOQ8rIIOkPSjv/VHV6LUrXH60qjVPuLV0bVP/VPwh6PMSY6wrN5Y2Qa8vPfBv7L7Rozc/xVi8dAgjiCYQSfWDdJElpKyFDWoDHIHaQL7qkew+EUCT51wd9huP+VypPiPJHImHSswFBF3SOJHfphEmqq045/Jb+z6c1uLlxtf3uDScTXhJ+d8liH9D0zFiJN6Vkimp0ytP2tnASQy4FIq20bU62Xk3ltOuDM0PaIqlzx/G+601ZT6DRqS4sTXMjxitFUAkUBTlU78ofzGrj+3dThueJWnOldtDGZrnJz/4OeZChtoqtbn/Om8Oh7y4ogoTZfSs9toZ6tl5N5b6pHdNe6ERmWnBxBtA55V94+KJFfbDxc9hCu/gOLqDFD0iLlfpaDEyb8BYA32Smb3jl4rwGzdIRH9W4p4H5geIfn64OQEPEohaxm59/OiGm3DSi+ysYL14aS6w7X9rlLb/lsNuXD3f4Pmx1GZxEt/vFUACQyoEOxOuWjnw/0sL/5SRtuvWB9sLSorNj9AFe+i6aSfAUKwuvLkJVCl18o77/scO2/ILf5BcrwpkZcekJCNgTe8pbQnf39IPviLdRT2uyg9vGh/vrd/HNfv1lXlE/jNV2QKK7WuJdh3D+mYEfEYTpSCT8t77vuK7fntQRY/0RP5SvnKZ4TMamO/ByerqewHS9aQ2zcxSQj9QWfi2+SSXT9/OaHuJMfvVYRo940sBx7GRPEipAKd8GlZsfnLtu3qnKUrAlxbvdRe9MTsT0wEk9XUIenDO9bT46MIBxlUBUaR+Nxr984FMCt7BmyMpgrOukzGq2TF5i+brXFy2k1duPaEIpCefFymsnU4uXTnD2jHC6h4CsQx55TiNX0TY/eOEqNJjNvpxg/K+zfdXDu72tGJvPqO+KgvRNi6X1tot59yvd2xoPmavXID2P3vHrb7Rv7SNpy9dHqeCV7712H0heN0r+Gzj6gsHy2+v7bvBK39JXv+X8Fnv75eX6+v19c/i/X/ABi6kt63tvI9AAAAAElFTkSuQmCC">
<title>万宝楼开抢看板 · 已关闭</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0e1116;color:#e8eef7;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;padding:24px;box-sizing:border-box}
.box{max-width:360px;background:#171c25;border:1px solid #232b38;border-radius:14px;padding:24px;text-align:center;line-height:1.7}
h1{font-size:20px;line-height:1.4;margin:0 0 8px}p{margin:0;color:#9aa6b8;font-size:15px}</style></head>
<body><div class="box"><h1>手机看板已关闭</h1><p>请在电脑上的万宝楼监控小组件底部点「设置」，勾选「启用手机看板」并保存，即可重新用手机访问本页。</p></div></body></html>
"""

BOARD_WRONG_URL_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/png" sizes="32x32" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<title>万宝楼开抢看板 · 请使用专属地址</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0e1116;color:#e8eef7;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;padding:24px;box-sizing:border-box}
.box{max-width:360px;background:#171c25;border:1px solid #232b38;border-radius:14px;padding:24px;text-align:center;line-height:1.7}
h1{font-size:20px;line-height:1.4;margin:0 0 8px}p{margin:0;color:#9aa6b8;font-size:15px}</style></head>
<body><div class="box"><h1>请使用专属看板地址</h1><p>同一局域网可能有多台电脑在运行本工具。请在电脑小组件底部复制完整的「手机看板」地址（包含 /b/ 后面的专属标识）打开本页。</p></div></body></html>
"""


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "WBLBridge/1.0"
    store = None
    cfg = None

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    def _is_loopback(self):
        try:
            addr = self.client_address[0]
            return addr in ("127.0.0.1", "::1") or addr.startswith("::ffff:127.")
        except Exception:
            return False

    def _post_origin_ok(self):
        """POST 若带 Origin 必须来自万宝楼页面白名单或浏览器扩展；无 Origin 的本机脚本放行。
        与 _cors 共用同一份来源白名单，防止本机浏览器打开的任意网页用 text/plain 简单请求绕过 CORS。"""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        return _is_allowed_web_origin(origin) or _is_extension_origin(origin)

    def _board_on(self):
        return bool(self.cfg.get("mobile_board_enabled", False))

    def _board_rate_limited(self):
        if self._is_loopback():
            return False
        ip = self.client_address[0]
        now = time.time()
        with _BOARD_FAIL_LOCK:
            rec = _BOARD_FAILS.get(ip)
            if not rec:
                return False
            if rec[1] <= now:
                _BOARD_FAILS.pop(ip, None)
                return False
            return rec[0] >= BOARD_FAIL_LIMIT

    def _note_board_fail(self):
        if self._is_loopback():
            return
        ip = self.client_address[0]
        now = time.time()
        with _BOARD_FAIL_LOCK:
            rec = _BOARD_FAILS.get(ip)
            if not rec or rec[1] <= now:
                rec = [0, now + BOARD_FAIL_WINDOW_SEC]
            rec[0] += 1
            _BOARD_FAILS[ip] = rec
            if len(_BOARD_FAILS) > 256:
                for k in [k for k, v in _BOARD_FAILS.items() if v[1] <= now]:
                    _BOARD_FAILS.pop(k, None)

    def _cors(self):
        # 允许万宝楼页面（油猴 fallback fetch）和本机浏览器扩展跨域访问；与 POST 共用 _is_allowed_web_origin 白名单
        origin = (self.headers.get("Origin") or "").strip()
        ext_origin = _is_extension_origin(origin)
        if _is_allowed_web_origin(origin) or (ext_origin and self._is_loopback()):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            # 油猴脚本 fetch 兜底从万宝楼页面访问本机 127.0.0.1 时，Chrome 私有网络访问预检也要求此响应头
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html, code=200):
        body = html.encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        local = self._is_loopback()
        if not local and self._board_rate_limited():
            self._json({"ok": False, "error": "too many attempts"}, 429)
            return
        board_ok = local or self._board_on()
        token = str((self.cfg or {}).get("board_token") or "").strip()
        prefix = ("/b/" + token) if token else ""
        if prefix and path == prefix:
            # 统一跳到带尾斜杠的地址，保证页面内相对 api/state 请求落在同一专属路径下
            self.send_response(302)
            self._cors()
            self.send_header("Location", prefix + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if prefix and path == prefix + "/":
            if not board_ok:
                self._html(BOARD_OFF_HTML, 403)
            else:
                self._html(MOBILE_HTML)
        elif prefix and path == prefix + "/api/state":
            if not board_ok:
                self._json({"ok": False, "error": "mobile board disabled"}, 403)
            else:
                self._json(self.store.state())
        elif path in ("/", "/index.html"):
            if not board_ok:
                self._html(BOARD_OFF_HTML, 403)
            elif local:
                # 本机调试/本机浏览器打开；手机端必须使用带专属标识的 /b/<token>/ 地址
                self._html(MOBILE_HTML)
            else:
                self._note_board_fail()
                self._html(BOARD_WRONG_URL_HTML, 403)
        elif path == "/api/state":
            # 本机永远可用（关闭手机看板只是禁止局域网访问）；局域网必须带专属标识
            if local:
                self._json(self.store.state())
            elif not self._board_on():
                self._json({"ok": False, "error": "mobile board disabled"}, 403)
            else:
                self._note_board_fail()
                self._json({"ok": False, "error": "board token required"}, 403)
        elif path == "/api/focus":
            # 本机油猴脚本和浏览器扩展轮询高亮指令；扩展持续轮询同时作为在线心跳
            if not local:
                self._json({"ok": False, "error": "local only"}, 403)
            else:
                if parse_qs(urlparse(self.path).query).get("client", [""])[0] == "extension":
                    q = parse_qs(urlparse(self.path).query)
                    self.store.note_extension(
                        version=(q.get("ver") or [""])[0],
                        browser=(q.get("browser") or [""])[0],
                    )
                self._json({"ok": True, "focus": self.store.get_focus()})
        elif path == "/ws/extension":
            if not local:
                self._json({"ok": False, "error": "local only"}, 403)
            else:
                self._handle_ws_extension()
        elif path == "/api/ping":
            if not local:
                self._json({"ok": False, "error": "local only"}, 403)
            else:
                self._json({"ok": True, "serverNow": int(time.time() * 1000)})
        elif path == "/wbl-monitor.user.js":
            # 仅本机可下载；按 config.json 的当前端口动态注入油猴脚本，改端口后重新打开此地址更新脚本即可
            if not local:
                self._json({"ok": False, "error": "local only"}, 403)
            else:
                fp = USERSCRIPT_PATH
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        text = f.read()
                    port = _cfg_int((self.cfg or {}).get("port"), 17873, 1024, 65535)
                    port_pat = re.compile(r"const BRIDGE_PORT\s*=\s*\d+;")
                    text, n_port = port_pat.subn(f"const BRIDGE_PORT = {port};", text, count=1)
                    if n_port != 1:
                        self._json({"ok": False, "error": "userscript BRIDGE_PORT placeholder missing"}, 500)
                        return
                    body = text.encode("utf-8")
                    self.send_response(200)
                    self._cors()
                    self.send_header("Content-Type", "text/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    self._json({"ok": False, "error": "userscript not found"}, 404)
        elif path.startswith("/b/"):
            # 路径里的看板标识不正确：计入该 IP 的失败次数，防止在公共网络上暴力尝试
            first = path[len("/b/"):].split("/", 1)[0]
            if not (token and first == token):
                self._note_board_fail()
            self._json({"ok": False, "error": "not found"}, 404)
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def _ws_send_frame(self, conn, opcode, payload=b""):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        header = bytearray([0x80 | int(opcode)])
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack("!H", n)
        else:
            header.append(127)
            header += struct.pack("!Q", n)
        conn.sendall(bytes(header) + payload)

    def _ws_try_parse_frame(self, buf):
        """从缓冲区解析一个客户端 WebSocket 帧（支持分片/分次 recv/一次多帧），返回 (fin, opcode, payload) 或 None。"""
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        ln = b1 & 0x7F
        off = 2
        if ln == 126:
            if len(buf) < 4:
                return None
            ln = struct.unpack("!H", bytes(buf[2:4]))[0]
            off = 4
        elif ln == 127:
            if len(buf) < 10:
                return None
            ln = struct.unpack("!Q", bytes(buf[2:10]))[0]
            off = 10
        if ln > 1024 * 1024:
            raise ValueError("ws frame too large")
        if masked:
            if len(buf) < off + 4:
                return None
            key = bytes(buf[off:off + 4])
            off += 4
        else:
            # 浏览器客户端发往服务端的帧必须带 mask
            raise ValueError("unmasked client frame")
        if len(buf) < off + ln:
            return None
        payload = bytes(buf[off:off + ln])
        if masked:
            payload = bytes(payload[i] ^ key[i % 4] for i in range(len(payload)))
        del buf[:off + ln]
        return fin, opcode, payload

    def _handle_ws_extension(self):
        """给浏览器扩展提供 WebSocket 心跳通道，防止 MV3 Service Worker 被浏览器回收。"""
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not (origin.startswith("chrome-extension://") or origin.startswith("moz-extension://") or
                origin.startswith("safari-web-extension://")):
            self._json({"ok": False, "error": "extension origin required"}, 403)
            return
        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        if not key:
            self._json({"ok": False, "error": "websocket key required"}, 400)
            return
        try:
            accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
        except Exception:
            self._json({"ok": False, "error": "bad websocket key"}, 400)
            return
        self.close_connection = True
        conn = self.connection
        try:
            conn.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii"))
            self._ws_send_frame(conn, 0x1, json.dumps({"type": "ready", "at": int(time.time() * 1000)}))
            conn.settimeout(0.5)
            last_hb = time.time()
            buf = bytearray()
            frag_opcode = None
            frag_payload = bytearray()
            while True:
                while True:
                    frame = self._ws_try_parse_frame(buf)
                    if frame is None:
                        break
                    fin, opcode, payload = frame
                    if opcode == 0x8:  # close
                        return
                    if opcode == 0x9:  # ping -> pong 回显去掉 mask 后的真实负载
                        self._ws_send_frame(conn, 0xA, payload)
                        continue
                    if opcode == 0xA:  # pong
                        continue
                    if opcode == 0x0:  # continuation
                        if frag_opcode is None:
                            return
                        frag_payload.extend(payload)
                        if len(frag_payload) > 64 * 1024:
                            return
                        if fin:
                            frag_opcode = None
                            frag_payload = bytearray()
                        continue
                    if opcode in (0x1, 0x2):
                        if not fin:
                            frag_opcode = opcode
                            frag_payload = bytearray(payload)
                        # 其它文本/二进制消息目前无需处理
                if time.time() - last_hb >= EXT_WS_HEARTBEAT_SEC:
                    self._ws_send_frame(conn, 0x1, json.dumps({"type": "heartbeat", "at": int(time.time() * 1000)}))
                    last_hb = time.time()
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
        except Exception:
            pass

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/snapshot", "/api/focus-report", "/api/focus-claim"):
            self._json({"ok": False, "error": "not found"}, 404)
            return
        if not self._is_loopback():
            # 只接受本机浏览器油猴脚本 / 扩展上报，防止局域网其它设备伪造快照
            self._json({"ok": False, "error": "forbidden"}, 403)
            return
        if not self._post_origin_ok():
            self._json({"ok": False, "error": "origin not allowed"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 2 * 1024 * 1024:
                raise ValueError("bad length")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not object")
            if path == "/api/focus-report":
                self.store.set_focus_diag(data)
                self._json({"ok": True, "serverNow": int(time.time() * 1000)})
                return
            if path == "/api/focus-claim":
                claimed = self.store.claim_focus(data.get("ts"), data.get("clientId"))
                self._json({"ok": True, "claimed": bool(claimed), "serverNow": int(time.time() * 1000)})
                return
            accepted = self.store.update(data)
            resp = {"ok": True, "serverNow": int(time.time() * 1000), "version": self.store.version}
            if not accepted:
                resp["stale"] = True
            focus = self.store.get_focus()
            if focus:
                resp["focus"] = focus
            self._json(resp)
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 400)


class BridgeServer:
    def __init__(self, cfg, store):
        self.cfg = cfg
        ensure_board_token(cfg)
        self.store = store
        handler = type("BoundHandler", (BridgeHandler,), {"store": store, "cfg": cfg})
        self.httpd = ThreadingHTTPServer((cfg.get("bind", "0.0.0.0"), int(cfg.get("port", 17873))), handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        try:
            self.httpd.shutdown()
        except Exception:
            pass
        try:
            self.httpd.server_close()
        except Exception:
            pass


def lan_ip():
    try:
        s = __import__("socket").socket(__import__("socket").AF_INET, __import__("socket").SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    # 单独运行桥服务（仅调试用；正式使用请运行 wbl_widget.py）
    import queue
    cfg = load_config()
    q = queue.Queue()
    eng = AlertEngine(cfg, q)
    st = Store(cfg, eng)
    srv = BridgeServer(cfg, st)
    srv.start()
    print(f"bridge listening on http://{lan_ip()}:{cfg['port']}")
    try:
        while True:
            time.sleep(1)
            eng.tick(st.items, int(time.time() * 1000))
    except KeyboardInterrupt:
        pass
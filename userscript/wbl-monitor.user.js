// ==UserScript==
// @name         万宝楼开抢监控 · 关注列表桥
// @namespace    wbl-monitor.local
// @version      1.3.22
// @description  读取你已打开的万宝楼关注列表（关注的角色 / 外观 / 家园蓝图，公示期剩余时间 / 登录态），上报给本机桌面小组件做置顶倒计时提醒；网页端所有倒计时下方显示具体日期时间。只读数据，不做任何购买操作。
// @match        https://jx3.seasunwbl.com/*
// @icon         https://jx3.seasunwbl.com/favicon.ico
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      127.0.0.1
// @connect      localhost
// @connect      trade-api.seasunwbl.com
// ==/UserScript==

(function () {
  'use strict';

  // 桌面小组件本地桥地址（与 desktop/config.json 的 port 保持一致）
  // 端口由桌面桥在 /wbl-monitor.user.js 按 config.json 动态注入；直接安装本地文件时使用默认 17873
  const SCRIPT_VERSION = '1.3.22';
  const BRIDGE_PORT = 17873;
  const BRIDGE = 'http://127.0.0.1:' + BRIDGE_PORT;
  const LOGIN_EXPIRED_CODES = [-3, 401, -401]; // 明确登录失效码（含 HTTP 401）置为未登录；限流/维护等其它错误保留旧数据继续重试
  const API = 'https://trade-api.seasunwbl.com';
  const POLL_MS = 3000;        // 刷新关注列表接口的间隔
  const HEARTBEAT_MS = 1000;   // 向桌面组件保活的间隔（后台标签页会被浏览器节流，属正常）
  const STALE_MS = 15000;      // 接口超过这么久没成功，状态标「数据陈旧」
  const ANCHOR_TOL_MS = 5000;  // 截止时间新锚点与已锚定值偏差小于该值时保持旧锚点，避免漂移
  const LEADER_KEY = 'wbl_mon_leader_v1';
  const TAB_ID = 'tab_' + Math.random().toString(36).slice(2) + '_' + Date.now().toString(36);
  const STATE_TEXT = { 1: '已下架', 2: '公示中', 3: '公示中', 4: '已下架', 5: '在售中', 6: '已售出', 7: '已下架', 8: '已下架' };
  const MONITOR_TYPES = [2, 3, 4]; // 2=关注的角色，3=关注的外观，4=关注的家园蓝图
  const TYPE_TAB = { 2: 'role', 3: 'skin', 4: 'blueprint' };
  const TYPE_KEY_MAP = {
    '2': 2, '3': 3, '4': 4,
    role: 2, roles: 2, '角色': 2,
    skin: 3, skins: 3, appearance: 3, '外观': 3,
    blueprint: 4, blueprints: 4, home: 4, '家园蓝图': 4,
  };
  const PENDING_FOCUS_KEY = 'wbl_pending_focus_v1';
  const FOCUS_NAV_LOCK_KEY = 'wbl_focus_nav_lock_v1';
  const BOOT_AT = Date.now();
  const PURCHASE_BASE = 'https://jx3.seasunwbl.com/buyer';

  const W = (typeof unsafeWindow !== 'undefined' && unsafeWindow) ? unsafeWindow : window;
  const log = (...a) => { try { console.log('[WBL-MON]', ...a); } catch (e) {} };
  function isFollowPage() { return location.pathname.indexOf('/follow') === 0; }
  function isBuyerPage() { return location.pathname.indexOf('/buyer') === 0; }
  function extHandlesTabs() {
    // 本浏览器装有“关注页切换助手”扩展时，由扩展负责切换/导航已有标签，避免油猴和扩展同时跳转
    try { return !!(document.documentElement && document.documentElement.getAttribute('data-wbl-ext-v1') === '1'); }
    catch (e) { return false; }
  }
  function waitForExtDecision(cb) {
    // 扩展的 content.js 与本脚本都在 document-start 执行，先后顺序不保证：
    // 未看到标记时短暂等待属性出现，避免两边同时抢导航。
    if (extHandlesTabs()) { cb(true); return; }
    let done = false;
    let obs = null;
    let timer = null;
    function finish(v) {
      if (done) return;
      done = true;
      try { if (obs) obs.disconnect(); } catch (e) {}
      if (timer) { clearTimeout(timer); timer = null; }
      cb(!!v);
    }
    try {
      if (typeof MutationObserver !== 'undefined') {
        obs = new MutationObserver(function () { if (extHandlesTabs()) finish(true); });
        if (document.documentElement) {
          obs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-wbl-ext-v1'] });
        } else {
          obs.observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-wbl-ext-v1'] });
        }
      }
    } catch (e) {}
    timer = setTimeout(function () { finish(extHandlesTabs()); }, 120);
  }
  const URL_FOCUS_TS = (function () {
    try { return Number(new URLSearchParams(location.search).get('wbl_focus_ts') || 0) || 0; }
    catch (e) { return 0; }
  })();

  let seq = 0;
  let snapshotSeq = 0;          // 快照单调递增序号，配合 TAB_ID 让桥端丢弃乱序迟到的旧快照
  let snapshotInFlight = false; // 同一时刻只允许一个快照上报请求在途，避免请求顺序乱掉
  let queuedSnapshot = null;    // 在途期间只保留最新一份待发快照
  let bridgeOk = null;
  let lastRes = null;          // 最近一次成功解析的接口结果 { items, diag }
  let lastResAt = 0;           // 最近一次接口成功的时间戳（锚定 deadline 用）
  let isLeaderTab = false;     // 是否为主标签页（多开时只有一个标签上报）
  let apiLogin = null;         // { ok:true } 或 { ok:false, msg }
  let lastError = '';
  let lastPollAt = 0;
  let polling = false;
  let lastPayloadStr = '';
  let badgeEl = null;
  let lastFocusDiag = null;     // 最近一次高亮指令的处理结果，随快照上报便于排查浏览器差异
  let publicRowCache = null;    // 单次扫描内缓存祖先节点的“公示期/在售期”分类，避免每个倒计时 span 重复读大容器文本

  function now() { return Date.now(); }
  function currentFollowTab() {
    try { return (new URLSearchParams(location.search).get('t') || 'skin').toLowerCase(); }
    catch (e) { return 'skin'; }
  }
  function toNum(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  function coerceMonitorType(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = toNum(v);
    if (n !== null && MONITOR_TYPES.indexOf(n) >= 0) return n;
    const k = String(v).trim().toLowerCase();
    if (TYPE_KEY_MAP[k] !== undefined) return TYPE_KEY_MAP[k];
    if (k.indexOf('blueprint') >= 0 || k.indexOf('家园') >= 0) return 4;
    if (k.indexOf('role') >= 0 || k.indexOf('角色') >= 0) return 2;
    if (k.indexOf('skin') >= 0 || k.indexOf('appearance') >= 0 || k.indexOf('外观') >= 0) return 3;
    return null;
  }
  function isLoginExpiredMessage(msg) {
    const s = String(msg || '');
    if (!s) return false;
    return /(请先登录|未登录|登录(?:状态)?(?:已)?(?:失效|过期)|重新登录|unauthorized|not\s*logged\s*in)/i.test(s);
  }
  function isLoginExpiredResult(res) {
    if (!res) return false;
    const code = toNum(res.code);
    if (code !== null && LOGIN_EXPIRED_CODES.indexOf(code) >= 0) return true;
    return isLoginExpiredMessage(res.msg || res.message || '');
  }

  // ---------------- JSONP（万宝楼自己的接口就是 JSONP 形式） ----------------
  function jsonp(url, timeout) {
    timeout = timeout || 8000;
    return new Promise((resolve, reject) => {
      const cb = '__wblmon_cb_' + now().toString(36) + '_' + (++seq);
      const s = document.createElement('script');
      let done = false;
      const timer = setTimeout(() => { finish(); reject(new Error('jsonp timeout')); }, timeout);
      function finish() {
        if (done) return;
        done = true;
        clearTimeout(timer);
        try { delete W[cb]; } catch (e) { W[cb] = undefined; }
        try { if (s.parentNode) s.parentNode.removeChild(s); } catch (e) {}
      }
      W[cb] = function (data) { finish(); resolve(data); };
      s.onerror = function () { finish(); reject(new Error('jsonp script error')); };
      s.async = true;
      s.src = url + (url.indexOf('?') >= 0 ? '&' : '?') + 'callback=' + encodeURIComponent(cb);
      (document.head || document.documentElement).appendChild(s);
    });
  }

  function apiUrl(path) {
    const qs = new URLSearchParams({
      req_id: 'wblmon' + now().toString(36) + Math.random().toString(36).slice(2, 10),
      game_id: 'jx3',
      __ts__: String(now()),
    });
    return API + path + '?' + qs.toString();
  }

  // ---------------- 数据规范化 ----------------
  function normalizeItem(raw, typeKey) {
    if (!raw || typeof raw !== 'object') return null;
    const idRaw = raw.consignment_id !== undefined ? raw.consignment_id
      : (raw.id !== undefined ? raw.id : (raw.goods_id !== undefined ? raw.goods_id : raw.consignmentId));
    if (idRaw === undefined || idRaw === null) return null;
    const st = toNum(raw.state !== undefined ? raw.state : (raw.follow_state !== undefined ? raw.follow_state : raw.status));
    let price = null;
    if (raw.goods_price !== undefined) { const v = toNum(raw.goods_price); if (v !== null) price = v / 100; } // 分 → 元
    else if (raw.price !== undefined) price = toNum(raw.price);
    let avg30 = null;
    if (raw.avg_price_30 !== undefined) { const v = toNum(raw.avg_price_30); if (v !== null) avg30 = v / 100; }
    else if (raw.avg30 !== undefined) avg30 = toNum(raw.avg30);
    let remain = null;
    const rk = ['remaining_time', 'remain_time', 'remaining_seconds', 'left_time', 'remainingTime'];
    for (const k of rk) { if (raw[k] !== undefined) { remain = toNum(raw[k]); break; } }
    const name = String(raw.goods_name !== undefined ? raw.goods_name
      : (raw.name !== undefined ? raw.name : (raw.title !== undefined ? raw.title : (raw.appearance_name || ''))));
    let type = coerceMonitorType(raw.type);
    if (type === null) type = coerceMonitorType(typeKey);
    if (type === null) type = 3; // 未命中时保留，按旧逻辑兼容为外观，避免整个关注列表被过滤成空
    let url = '';
    if (raw.jump_url) url = String(raw.jump_url);
    else if (raw.url) url = String(raw.url);
    else if (name) url = PURCHASE_BASE + '?t=' + (type === 2 ? 'role' : type === 4 ? 'blueprint' : 'skin') + '&from_follow=1&appearance_name=' + encodeURIComponent(name);
    return {
      id: String(idRaw),
      name: name,
      price: price === null ? null : Math.round(price * 100) / 100,
      avg30: avg30 === null ? null : Math.round(avg30 * 100) / 100,
      state: st === null ? 0 : st,
      stateText: STATE_TEXT[st] || (st === null ? '' : String(st)),
      remainSec: remain,
      pinned: !!(raw.is_pinned !== undefined ? raw.is_pinned : raw.pinned),
      type: type,
      url: url,
    };
  }

  function parseFollowPayload(json) {
    if (!json || typeof json !== 'object') return { ok: false, code: null, msg: '接口返回为空' };
    const code = toNum(json.code);
    const msg = json.msg || json.message || '';
    if (code !== null && (code <= 0 || LOGIN_EXPIRED_CODES.indexOf(code) >= 0)) {
      return { ok: false, code: code, msg: msg || ('接口返回 code ' + code) };
    }
    const data = (json.data !== undefined && json.data !== null) ? json.data : json;
    const follow = data && data.follow;
    if (!follow && !Array.isArray(data) && !(data && Array.isArray(data.list)) && isLoginExpiredMessage(msg)) {
      return { ok: false, code: code, msg: msg };
    }
    const items = [];
    const pushArr = (arr, typeKey) => {
      if (!Array.isArray(arr)) return;
      arr.forEach(r => {
        const it = normalizeItem(r, typeKey);
        // 关注列表接口会同时返回角色(2)、外观(3)、家园蓝图(4)三组，全部上报，由桌面设置决定监控哪些
        if (it) {
          if (MONITOR_TYPES.indexOf(Number(it.type)) < 0) it.type = coerceMonitorType(typeKey) || 3;
          items.push(it);
        }
      });
    };
    if (follow && typeof follow === 'object') {
      Object.keys(follow).forEach(k => {
        const v = follow[k];
        if (Array.isArray(v)) pushArr(v, k);
        else if (v && typeof v === 'object') {
          const l = v.list || v.items || v.follow_list;
          if (Array.isArray(l)) pushArr(l, k);
        }
      });
    } else if (Array.isArray(data)) {
      pushArr(data, null);
    } else if (data && Array.isArray(data.list)) {
      pushArr(data.list, null);
    }
    const diag = {
      code: code,
      dataKeys: (data && typeof data === 'object') ? Object.keys(data).slice(0, 20) : [],
      followKeys: (follow && typeof follow === 'object') ? Object.keys(follow).slice(0, 10) : [],
      followSizes: {},
      sampleItem: items[0] || null,
      err: lastError,
    };
    if (follow && typeof follow === 'object') {
      Object.keys(follow).forEach(k => {
        const v = follow[k];
        diag.followSizes[k] = Array.isArray(v) ? v.length : (v && typeof v === 'object' ? Object.keys(v).slice(0, 8) : typeof v);
      });
    }
    return { ok: true, items: items, diag: diag };
  }

  // ---------------- 兜底：从页面 DOM 读取（接口改版时用） ----------------
  function parseDomItems() {
    const out = [];
    const tab = currentFollowTab();
    if (tab !== 'role' && tab !== 'skin' && tab !== 'blueprint') return out;
    const domType = tab === 'role' ? 2 : (tab === 'blueprint' ? 4 : 3);
    let rows = [];
    try { rows = Array.from(document.querySelectorAll('tr,[class*="followItemWrap"]')); } catch (e) {}
    let idx = 0;
    const dupCount = {};
    rows.forEach(tr => {
      const text = (tr.innerText || '').replace(/\s+/g, ' ').trim();
      if (!text || text.indexOf('商品信息') >= 0) return;
      let price = null;
      let avg = null;
      try {
        const rmbEls = tr.querySelectorAll ? Array.from(tr.querySelectorAll('[rmb]')) : [];
        if (rmbEls.length) {
          price = parseRmbAttr(rmbEls[0].getAttribute('rmb'));
          if (rmbEls.length > 1) avg = parseRmbAttr(rmbEls[1].getAttribute('rmb'));
        }
      } catch (e) {}
      if (price === null) price = extractFirstPrice(text, tr);
      const prices = text.match(/[¥￥]\s*([\d,]+(?:\.\d+)?)/g) || [];
      if (avg === null && prices[1]) avg = toNum(prices[1].replace(/[¥￥,\s]/g, ''));
      if (price === null) return;
      const remainSec = parseRemainSec(text);
      let state = 0;
      if (text.indexOf('已售出') >= 0) state = 6;
      else if (text.indexOf('在售中') >= 0) state = 5;
      else if (text.indexOf('公示中') >= 0) state = 3;
      else if (text.indexOf('已下架') >= 0) state = 1;
      if (!state) return;
      let name = '';
      try {
        const el = tr.querySelector('[class*="skinName"], [class*="goodsName"], [class*="goods_name"], [class*="productName"], [class*="itemName"]');
        if (el) name = (el.getAttribute('title') || el.innerText || '').trim();
      } catch (e) {}
      if (!name) {
        // 真实页面用图片图标渲染 ¥，不能依赖文本里的 ¥ 截断；优先截到第一个独立两位小数金额（价格）之前
        let cut = text;
        const pm = cut.match(/(?:^|\s)[0-9][0-9,]*\.[0-9]{2}(?=\s|$)/);
        if (pm) {
          cut = cut.slice(0, pm.index);
        } else {
          const cur = cut.search(/[¥￥]/);
          if (cur >= 0) cut = cut.slice(0, cur);
          else cut = cut.split(/\s+(?:公示中|在售中|已售出|已下架|\d+\s*(?:时|小时|分|秒))/)[0];
        }
        name = cut.replace(/^[0-9\s#.]+/, '').trim().slice(0, 40) || ('商品' + idx);
      }
      let url = '';
      try {
        const a = tr.querySelector('a[href*="buyer"], a[href*="detail"], a[href*="goods"]');
        if (a) url = a.href;
      } catch (e) {}
      // ID 尽量稳定：优先取行上的商品编号属性，否则用「名称#价格」并只为重复项追加序号
      let id = '';
      try {
        id = tr.getAttribute('data-consignment-id') || tr.getAttribute('data-consignment_id') || tr.getAttribute('data-id') || '';
      } catch (e) {}
      if (!id) {
        try {
          const cb = tr.querySelector ? tr.querySelector('input[type="checkbox"][value]') : null;
          if (cb) id = cb.value || cb.getAttribute('value') || '';
        } catch (e) {}
      }
      if (!id) {
        const base = 'dom:' + name + '#' + (price === null ? '' : price);
        dupCount[base] = (dupCount[base] || 0) + 1;
        id = base + (dupCount[base] > 1 ? '#' + dupCount[base] : '');
      }
      out.push({
        id: id,
        name: name, price: price, avg30: avg, state: state, stateText: STATE_TEXT[state] || '',
        remainSec: remainSec, pinned: text.indexOf('取消置顶') >= 0, type: domType, url: url,
      });
      idx++;
    });
    return out;
  }

  // ---------------- 组装快照 ----------------
  const deadlineCache = {}; // id -> 已锚定的截止时间（只在首次或偏差 >5 秒时重锚，心跳不再重算）
  const domDeadlineCache = {}; // id -> { remainSec, deadline }，DOM 文本未变化时保持旧锚点
  const domAnchorIds = {}; // 曾在 DOM 兜底快照中出现过的 id，用于切分组时只清理 DOM 侧锚点
  let apiAnchorIds = {}; // 最近一份接口快照的商品 id，DOM 侧清理时不能误删这些接口锚点

  function pickAnchor(id, fresh) {
    if (fresh === null || fresh === undefined || !isFinite(fresh)) return deadlineCache[id] || null;
    const prev = deadlineCache[id];
    if (prev && Math.abs(fresh - prev) <= ANCHOR_TOL_MS) return prev;
    deadlineCache[id] = fresh;
    return fresh;
  }

  function pickDomDeadline(id, remainSec, ts) {
    if (remainSec === null || remainSec === undefined || !isFinite(remainSec) || remainSec <= 0) {
      return deadlineCache[id] || null;
    }
    const prev = domDeadlineCache[id];
    if (prev && prev.remainSec === remainSec) {
      // DOM 倒计时文本没有刷新时不要把锚点按当前时间继续往后推
      return prev.deadline;
    }
    const dl = pickAnchor(id, ts + Math.round(remainSec * 1000));
    domDeadlineCache[id] = { remainSec: remainSec, deadline: dl };
    return dl;
  }

  function buildSnapshot() {
    const ts = now();
    const snapSeq = ++snapshotSeq;
    const page = { url: location.href, tab: (new URLSearchParams(location.search).get('t') || 'skin'), title: document.title || '' };
    const dataAge = lastResAt ? (ts - lastResAt) : 0;
    const stale = !!(lastRes && lastRes.ok && dataAge > STALE_MS);

    if (apiLogin && apiLogin.ok === false) {
      return {
        type: 'snapshot', ts: ts, seq: snapSeq, tabId: TAB_ID, page: page, source: 'none',
        login: { ok: false, msg: apiLogin.msg || '请先登录', code: apiLogin.code },
        items: [],
        diag: { hasApiData: false, source: 'none', err: lastError, tabId: TAB_ID, scriptVersion: SCRIPT_VERSION, focusDiag: lastFocusDiag || undefined },
      };
    }

    let items = [];
    let source = 'api';
    if (lastRes && lastRes.ok) {
      items = lastRes.items.map(it => {
        const copy = Object.assign({}, it);
        let dl = null;
        if (copy.state === 2 || copy.state === 3) {
          if (copy.remainSec !== null && copy.remainSec > 0) {
            // 用接口成功时刻 lastResAt 做锚点：remainSec 是那一刻的剩余秒数，心跳不再每秒重算
            dl = pickAnchor(copy.id, lastResAt + Math.round(copy.remainSec * 1000));
          } else if (copy.remainSec !== null && copy.remainSec <= 0) {
            // 已到开抢时刻：沿用已有锚点，避免每秒跳动触发告警重置
            dl = deadlineCache[copy.id] || lastResAt || ts;
          } else if (copy.state === 2 && deadlineCache[copy.id]) {
            dl = deadlineCache[copy.id];
          }
        } else if (copy.state === 5) {
          dl = deadlineCache[copy.id] || null;
        }
        copy.deadline = dl;
        return copy;
      });
    } else {
      // 接口失败/超时：尝试从页面 DOM 兜底
      const dom = parseDomItems();
      if (dom.length) {
        source = 'dom';
        items = dom.map(it => {
          const copy = Object.assign({}, it);
          copy.deadline = pickDomDeadline(copy.id, copy.remainSec, ts);
          return copy;
        });
      } else {
        // 接口失败且 DOM 也读不到任何商品：不要假装拿到了 api 空数据，交给桥端跳过基线登记
        source = 'none';
        items = [];
      }
    }

    // 登录态：以接口为准；接口没报未登录但页面明显是未登录（没有"余额"字样）则标未登录
    let login = { ok: true, msg: '' };
    if (!lastRes || !lastRes.ok) {
      const bodyText = (document.body && document.body.innerText) || '';
      if (bodyText && bodyText.indexOf('余额') < 0 && (bodyText.indexOf('请先登录') >= 0 || bodyText.indexOf('扫码登录') >= 0 || bodyText.indexOf('账号登录') >= 0)) {
        login = { ok: false, msg: '页面显示未登录' };
      }
    }
    const diag = Object.assign({}, (lastRes && lastRes.diag) || {}, {
      err: lastError,
      dataAgeMs: dataAge,
      stale: stale,
      hasApiData: !!(lastRes && lastRes.ok),
      source: source,
      leader: TAB_ID,
      tabId: TAB_ID,
      scriptVersion: SCRIPT_VERSION,
      focusDiag: lastFocusDiag || undefined,
      domCount: source === 'dom' ? items.length : undefined,
    });
    if (source !== 'none') {
      // 只保留下发列表里仍存在的商品锚点，避免长期运行后按历史商品 id 累积。
      // DOM 兜底快照只覆盖当前关注分组：此时只清理 DOM 侧锚点，保留接口侧锚点，
      // 否则 API 恢复或某轮缺少 remainSec 时会短暂丢失倒计时。
      const keep = {};
      items.forEach(function (it) { if (it && it.id !== undefined && it.id !== null) keep[String(it.id)] = true; });
      if (source === 'api') {
        apiAnchorIds = {};
        Object.keys(keep).forEach(function (k) { apiAnchorIds[k] = true; });
        Object.keys(deadlineCache).forEach(function (k) { if (!keep[k]) delete deadlineCache[k]; });
        Object.keys(domDeadlineCache).forEach(function (k) { if (!keep[k]) delete domDeadlineCache[k]; });
        Object.keys(domAnchorIds).forEach(function (k) { if (!keep[k]) delete domAnchorIds[k]; });
      } else if (source === 'dom') {
        Object.keys(domDeadlineCache).forEach(function (k) { if (!keep[k]) delete domDeadlineCache[k]; });
        Object.keys(domAnchorIds).forEach(function (k) {
          if (!keep[k]) {
            delete domAnchorIds[k];
            if (!apiAnchorIds[k]) delete deadlineCache[k];
          }
        });
        Object.keys(keep).forEach(function (k) { domAnchorIds[k] = true; });
      }
    }
    return { type: 'snapshot', ts: ts, seq: snapSeq, tabId: TAB_ID, page: page, source: source, login: login, items: items, diag: diag };
  }

  // ---------------- 主界面点选 → 浏览器内高亮对应商品行 ----------------
  let lastFocusTs = 0;
  let focusGeneration = 0;      // 每次开始处理新点击时递增，旧的异步等待/导航任务据此主动放弃
  let focusEl = null;
  let focusTimer = null;
  let focusHoldTimer = null;
  let pendingFocus = null;      // 页面尚未加载出目标行时持续重试 { f, startedAt }
  let pendingFocusTimer = null;
  let focusPolling = false;
  let focusOriginalStyles = new WeakMap();
  let lastFocusReportKey = '';
  let lastFocusReportAt = 0;

  function noteFocus(status, f, detail) {
    lastFocusDiag = {
      at: now(),
      status: status || '',
      detail: detail || '',
      ts: (f && f.ts) || 0,
      id: (f && f.id !== undefined && f.id !== null) ? String(f.id) : '',
      name: (f && f.name) ? String(f.name) : '',
    };
    reportFocusDiag();
  }

  function reportFocusDiag() {
    if (!lastFocusDiag) return;
    const key = String(lastFocusDiag.ts) + ':' + String(lastFocusDiag.status);
    const t = now();
    if (key === lastFocusReportKey && t - lastFocusReportAt < 2000) return;
    lastFocusReportKey = key;
    lastFocusReportAt = t;
    const payload = Object.assign({ tabId: TAB_ID, scriptVersion: SCRIPT_VERSION }, lastFocusDiag);
    const url = BRIDGE + '/api/focus-report';
    let body;
    try { body = JSON.stringify(payload); } catch (e) { return; }
    if (typeof GM_xmlhttpRequest === 'function') {
      try {
        GM_xmlhttpRequest({ method: 'POST', url: url, headers: { 'Content-Type': 'application/json' }, data: body, timeout: 3000 });
        return;
      } catch (e) {}
    }
    try { fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body, mode: 'cors', keepalive: true }).catch(function () {}); } catch (e) {}
  }

  function clearFocusVisual(el) {
    if (!el) return;
    try { el.classList.remove('wbl-mon-focus-row'); } catch (e) {}
    try {
      const st = el.style;
      const saved = focusOriginalStyles.get(el);
      if (st && saved) {
        Object.keys(saved).forEach(function (k) {
          const orig = saved[k];
          if (orig && orig.value) {
            try { st.setProperty(k, orig.value, orig.priority || ''); }
            catch (e) { try { st.removeProperty(k); } catch (e2) {} }
          } else {
            try { st.removeProperty(k); } catch (e) {}
          }
        });
      } else if (st && st.removeProperty) {
        ['outline', 'outline-offset', 'box-shadow', 'background-color', 'position', 'z-index'].forEach(function (k) {
          st.removeProperty(k);
        });
      }
      focusOriginalStyles.delete(el);
    } catch (e) {}
  }

  function applyFocusVisual(el) {
    if (!el) return;
    try { el.classList.add('wbl-mon-focus-row'); } catch (e) {}
    // 同时写内联样式：某些浏览器/页面样式重置或扩展环境里 class 样式可能不生效
    const props = ['outline', 'outline-offset', 'box-shadow', 'background-color', 'position', 'z-index'];
    try {
      const st = el.style;
      if (st && st.setProperty) {
        if (!focusOriginalStyles.has(el)) {
          const saved = {};
          props.forEach(function (k) {
            let value = '';
            let priority = '';
            try { value = st.getPropertyValue ? st.getPropertyValue(k) : ''; } catch (e) {}
            try { priority = st.getPropertyPriority ? st.getPropertyPriority(k) : ''; } catch (e) {}
            saved[k] = { value: value, priority: priority };
          });
          focusOriginalStyles.set(el, saved);
        }
        st.setProperty('outline', '3px solid #ffd54a', 'important');
        st.setProperty('outline-offset', '-3px', 'important');
        st.setProperty('box-shadow', '0 0 0 3px rgba(255,213,74,.85), 0 0 26px rgba(255,213,74,.95)', 'important');
        st.setProperty('background-color', 'rgba(255,213,74,.18)', 'important');
        st.setProperty('position', 'relative', 'important');
        st.setProperty('z-index', '20', 'important');
      }
    } catch (e) {}
  }

  function scrollRowIntoView(el, force) {
    if (!el) return;
    try {
      if (!force && el.getBoundingClientRect) {
        const r = el.getBoundingClientRect();
        const vh = (typeof window !== 'undefined' && window.innerHeight) ||
          (document.documentElement && document.documentElement.clientHeight) || 0;
        if (vh > 0 && r.bottom > 8 && r.top < vh - 8) return;  // 行仍在视口内就不抢滚动
      }
      if (force) el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
      else el.scrollIntoView({ behavior: 'auto', block: 'center', inline: 'nearest' });
    } catch (e) { try { el.scrollIntoView(); } catch (e2) {} }
  }

  function stopFocusHold() {
    if (focusHoldTimer) {
      clearInterval(focusHoldTimer);
      focusHoldTimer = null;
    }
  }

  function ensureFocusStyle() {
    if (document.getElementById('wbl-mon-focus-style')) return;
    try {
      const st = document.createElement('style');
      st.id = 'wbl-mon-focus-style';
      st.textContent =
        '.wbl-mon-focus-row{outline:3px solid #ffd54a !important;outline-offset:-3px !important;' +
        'box-shadow:0 0 0 3px rgba(255,213,74,.85),0 0 26px rgba(255,213,74,.95) !important;' +
        'background-color:rgba(255,213,74,.18) !important;position:relative !important;z-index:20 !important;' +
        'animation:wbl-mon-focus-pulse .8s ease-in-out infinite alternate !important;scroll-margin:120px !important}' +
        '.wbl-mon-focus-row>td,.wbl-mon-focus-row>th{background-color:rgba(255,213,74,.16) !important}' +
        '@keyframes wbl-mon-focus-pulse{from{box-shadow:0 0 0 2px rgba(255,213,74,.55),0 0 10px rgba(255,213,74,.55) !important}' +
        'to{box-shadow:0 0 0 4px rgba(255,213,74,1),0 0 32px rgba(255,213,74,1) !important}}' +
        '@media (prefers-reduced-motion:reduce){.wbl-mon-focus-row{animation:none !important}}';
      (document.head || document.documentElement).appendChild(st);
    } catch (e) {}
  }

  function parseRemainSegment(seg, allowRi) {
    // 天/日 后面可能只有“X天”而没有时分秒；只有明确处于“剩余/还有/倒计时”语境时才认“日”，避免日期误匹配
    let m = seg.match(/(\d+)\s*天(?:\s*(\d+)\s*(?:时|小时))?(?:\s*(\d+)\s*分)?(?:\s*(\d+)\s*秒)?/);
    if (m) return (+m[1]) * 86400 + (+(m[2] || 0)) * 3600 + (+(m[3] || 0)) * 60 + (+(m[4] || 0));
    if (allowRi) {
      m = seg.match(/(\d+)\s*日(?:\s*(\d+)\s*(?:时|小时))?(?:\s*(\d+)\s*分)?(?:\s*(\d+)\s*秒)?/);
      if (m) return (+m[1]) * 86400 + (+(m[2] || 0)) * 3600 + (+(m[3] || 0)) * 60 + (+(m[4] || 0));
    }
    m = seg.match(/(\d+)\s*(?:时|小时)\s*(\d+)\s*分\s*(\d+)\s*秒/);
    if (m) return (+m[1]) * 3600 + (+m[2]) * 60 + (+m[3]);
    m = seg.match(/(\d+)\s*(?:时|小时)\s*(\d+)\s*分/);
    if (m) return (+m[1]) * 3600 + (+m[2]) * 60;
    m = seg.match(/(\d+)\s*分\s*(\d+)\s*秒/);
    if (m) return (+m[1]) * 60 + (+m[2]);
    // 裸秒数也识别：页面行文本只剩“45秒”时 DOM 兜底仍需要拿到 deadline
    m = seg.match(/(\d+)\s*秒/);
    if (m) return +m[1];
    m = seg.match(/\b(\d{1,3}):(\d{2}):(\d{2})\b/);
    if (m) return (+m[1]) * 3600 + (+m[2]) * 60 + (+m[3]);
    m = seg.match(/\b(\d{1,3}):(\d{2})\b/);
    if (m) return (+m[1]) * 60 + (+m[2]);
    return null;
  }

  function stripDateText(text) {
    return String(text || '')
      // 先去掉“M月D日/号 HH:mm(:ss)”这类带冒号的时间，避免被后面的倒计时解析误认成 MM:SS
      .replace(/(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]\s*\d{1,2}:\d{2}(?::\d{2})?/g, ' ')
      .replace(/\d{1,4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]?(?:\s*\d{1,2}\s*(?:时|小时)(?:\s*\d{1,2}\s*分)?(?:\s*\d{1,2}\s*秒)?)?/g, ' ')
      .replace(/\d{1,2}\s*月\s*\d{1,2}\s*[日号](?:\s*\d{1,2}\s*(?:时|小时)(?:\s*\d{1,2}\s*分)?(?:\s*\d{1,2}\s*秒)?)?/g, ' ')
      // 剥离 12-18 20:00 / 12/18 20:00 这类不带年份的日期时间，避免 20:00 被当成 MM:SS 倒计时
      .replace(/\b\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\b/g, ' ')
      .replace(/\b\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2})?\b/g, ' ');
  }

  function parseRemainSec(text) {
    const s = stripDateText(text);
    // 优先解析最后一个“剩余/还有/倒计时/距…”关键词之后的部分，避免前面的开抢/结束日期被当天数
    let kwRe = /剩余(?:时间)?|还有|倒计时|距离|距/g, km, lastEnd = -1;
    while ((km = kwRe.exec(s))) lastEnd = km.index + km[0].length;
    if (lastEnd >= 0) {
      const tail = s.slice(lastEnd).replace(/^[\s:：]+/, '');
      const v = parseRemainSegment(tail, true);
      if (v !== null) return v;
    }
    // 没有语境时只认“天”不认“日”，防止日期里的“日/时”被误读
    return parseRemainSegment(s, false);
  }

  function parseRmbAttr(raw) {
    if (raw === null || raw === undefined) return null;
    const s = String(raw).trim();
    // 万宝楼价格节点的 rmb 属性固定为整数“分”（如 rmb="1500" 代表 15.00 元）。
    // 不符合整数分格式（如 "1500.0" / "15.00"）时不猜单位，返回 null 交给文本价格兜底。
    if (!/^\d+$/.test(s)) return null;
    const n = Number(s);
    if (!isFinite(n)) return null;
    return n / 100;
  }

  function extractFirstPrice(txt, el) {
    // 优先读页面结构化价格属性：万宝楼用图片图标渲染 ¥，innerText 里没有 ¥/￥ 符号
    if (el && typeof el.querySelector === 'function') {
      try {
        const rmbEl = el.querySelector('[rmb]');
        if (rmbEl) {
          const fromAttr = parseRmbAttr(rmbEl.getAttribute ? rmbEl.getAttribute('rmb') : rmbEl.rmb);
          if (fromAttr !== null) return fromAttr;
        }
      } catch (e) {}
    }
    const s = String(txt || '');
    let m = s.match(/[¥￥]\s*([0-9][0-9,]*(?:\.[0-9]+)?)/);
    if (m) return toNum(m[1].replace(/,/g, ''));
    // 无货币符号时取首个独立的两位小数金额（行文本里价格在最近30天均价之前）
    m = s.match(/(?:^|\s)([0-9][0-9,]*\.[0-9]{2})(?=\s|$)/);
    if (!m) return null;
    return toNum(m[1].replace(/,/g, ''));
  }
  function priceMatchesText(price, txt, el) {
    if (price === null) return true;
    const got = extractFirstPrice(txt, el);
    return got !== null && Math.abs(got - price) < 0.005;
  }

  function getFocusClassId(el) {
    let s = '';
    try {
      if (el) {
        if (typeof el.className === 'string') s += el.className;
        else if (el.className && typeof el.className.baseVal === 'string') s += el.className.baseVal;
        if (el.id) s += ' ' + el.id;
      }
    } catch (e) {}
    return s;
  }

  function isDetailOverlayElement(el) {
    // 商品详情弹窗里的信息块同样同时包含“商品名 + 价格”，
    // 高亮只允许落在关注列表行，不能落进详情弹窗/抽屉。
    // 第一遍：完整走完祖先链，只认显式弹窗标记；不能被某层文本规则提前 break 掉。
    let p = el;
    try {
      for (let depth = 0; p && depth < 14; depth++, p = p.parentElement) {
        if (p === document.body || p === document.documentElement) break;
        const tag = String(p.tagName || '').toUpperCase();
        if (tag === 'DIALOG') return true;
        let role = '';
        let ariaModal = '';
        try {
          role = p.getAttribute ? (p.getAttribute('role') || '') : (p.role || '');
          ariaModal = p.getAttribute ? (p.getAttribute('aria-modal') || '') : (p['aria-modal'] || '');
        } catch (e) {}
        if (/^(dialog|alertdialog)$/i.test(String(role)) || String(ariaModal) === 'true') return true;
        if (/(modal|dialog|drawer|popup|overlay|mask)/i.test(getFocusClassId(p))) return true;
      }
    } catch (e) {}
    // 第二遍：没有显式弹窗标记时，再用文本启发式兜底。
    // 详情块自身也可能带“在售期/公示期”，遇到同时包住列表的混合文本只跳过这一层的文本判断，
    // 不能 break 掉后续祖先（虽然显式标记已在第一遍查完，这里继续向上也便于外层标题兜底）。
    p = el;
    try {
      for (let depth = 0; p && depth < 14; depth++, p = p.parentElement) {
        if (p === document.body || p === document.documentElement) break;
        let txt = '';
        try { txt = p.innerText || p.textContent || ''; } catch (e) {}
        const compact = String(txt).replace(/\s+/g, ' ').trim();
        if (!compact) continue;
        if (compact.length > 4500) continue;
        if (/(商品详情|角色详情|外观详情|家园详情)/.test(compact)) {
          // 如果该祖先同时也包住关注列表，说明可能是页面混合根节点，跳过这一层的文本判断
          if (/(关注列表|在售期|公示期)/.test(compact)) continue;
          return true;
        }
      }
    } catch (e) {}
    return false;
  }

  function hasConsignmentId(el, id) {
    if (!el || !el.getAttribute) return false;
    const want = String(id);
    const names = ['data-consignment-id', 'data-consignment_id', 'data-id'];
    for (let i = 0; i < names.length; i++) {
      try {
        if (String(el.getAttribute(names[i])) === want) return true;
      } catch (e) {}
    }
    return false;
  }

  function findRowForItem(f) {
    if (!f || !f.name) return null;
    // 1) 若页面元素带商品编号属性，直接命中（跳过详情弹窗里的节点）
    try {
      if (f.id !== undefined && f.id !== null && String(f.id) !== '' && document.querySelectorAll) {
        const escId = String(f.id).replace(/["\\]/g, '\\$&');
        const byIdNodes = Array.from(document.querySelectorAll(
          '[data-consignment-id="' + escId + '"], [data-consignment_id="' + escId + '"], [data-id="' + escId + '"]'
        ));
        for (const node of byIdNodes) {
          if (!hasConsignmentId(node, f.id)) continue;
          if (isDetailOverlayElement(node)) continue;
          let row = null;
          try { row = node.closest ? node.closest('tr,[role="row"],li') : null; } catch (e) {}
          if (!row) row = node;
          if (row && row !== document.body && row !== document.documentElement && !isDetailOverlayElement(row)) return row;
        }
        // 万宝楼关注列表的行元素不带 data-id，但行内勾选框的 value 就是商品编号，可精确命中同名同价中的目标行
        const cbNodes = Array.from(document.querySelectorAll('input[type="checkbox"][value="' + escId + '"]'));
        for (const cb of cbNodes) {
          let cbVal = '';
          try { cbVal = cb.value || (cb.getAttribute ? cb.getAttribute('value') : '') || ''; } catch (e) {}
          if (String(cbVal) !== String(f.id)) continue;
          let row = null;
          try { row = cb.closest ? cb.closest('tr,[role="row"],li,[class*="followItemWrap"],[class*="followItem"],[class*="ItemWrap"]') : null; } catch (e) {}
          if (!row || row === document.body || row === document.documentElement) continue;
          if (isDetailOverlayElement(row)) continue;
          let rowTxt = '';
          try { rowTxt = (row.innerText || '').replace(/\s+/g, ' ').trim(); } catch (e) {}
          if (rowTxt && rowTxt.indexOf(String(f.name)) >= 0) return row;
        }
      }
    } catch (e) {}
    // 2) 按「商品名 + 价格」文本定位所在行，再按剩余时间区分同名同价的多条
    const name = String(f.name);
    const price = (typeof f.price === 'number' && isFinite(f.price)) ? f.price : null;
    const sels = 'tr,[role="row"],li,[class*="followItemWrap"],[class*="followItem"],[class*="Item"],[class*="row"],[class*="Row"],[class*="card"],[class*="Card"]';
    const pick = () => {
      const out = [];
      let nodes = [];
      try { nodes = Array.from(document.querySelectorAll(sels)); } catch (e) {}
      for (const el of nodes) {
        if (el.closest && el.closest('#wbl-mon-badge')) continue;
        if (isDetailOverlayElement(el)) continue;
        const txt = (el.innerText || '').replace(/\s+/g, ' ').trim();
        if (!txt || txt.length > 500) continue;
        if (txt.indexOf(name) < 0) continue;
        if (price !== null && !priceMatchesText(price, txt, el)) continue;
        if (txt.indexOf('商品信息') >= 0 && txt.length > 100) continue;
        out.push({ el: el, txt: txt });
      }
      if (!out.length) {
        // 兜底：不限 class，逐层找最小的同时包含名称与价格的容器
        try {
          nodes = Array.from(document.querySelectorAll('div,section,article,a'));
        } catch (e) { nodes = []; }
        for (const el of nodes) {
          if (el.children && el.children.length > 40) continue;
          if (isDetailOverlayElement(el)) continue;
          if (el.closest && el.closest('#wbl-mon-badge')) continue;
          const txt = (el.innerText || '').replace(/\s+/g, ' ').trim();
          if (!txt || txt.length > 400 || txt.indexOf(name) < 0) continue;
          if (price !== null && !priceMatchesText(price, txt, el)) continue;
          if (txt.indexOf('商品信息') >= 0 && txt.length > 100) continue;
          out.push({ el: el, txt: txt });
        }
      }
      return out;
    };
    let cands = pick();
    if (!cands.length) return null;
    // 优先使用整行容器（tr/li），整行文本里才带剩余时间；没有整行容器时再保留最内层候选容器
    try {
      const rowCands = cands.filter(c => c.el.matches && c.el.matches('tr,[role="row"],li,[class*="followItemWrap"],[class*="followItem"]'));
      if (rowCands.length) {
        cands = rowCands;
      } else {
        const innerEls = cands.filter(c => !cands.some(o => o.el !== c.el && c.el.contains && c.el.contains(o.el)));
        const seenEl = new Set();
        const pruned = [];
        for (const c of innerEls) {
          if (!seenEl.has(c.el)) { seenEl.add(c.el); pruned.push(c); }
        }
        if (pruned.length) cands = pruned;
      }
    } catch (e) {}
    cands.sort((a, b) => a.txt.length - b.txt.length);
    if (cands.length === 1) return cands[0].el;
    // 同名同价多条：先用页面剩余秒数和截止时间做最近匹配（页面倒计时刷新粒度约 1 秒，近邻容差 45 秒）；
    // 只有两行几乎并列时才用 dupIndex 打破平局；页面与本地时钟整体偏差较大时再退到 dupIndex+较宽容差校验。
    const withSec = cands.map(c => ({ el: c.el, txt: c.txt, sec: parseRemainSec(c.txt) })).filter(c => c.sec !== null);
    const dupIdx = (typeof f.dupIndex === 'number' && isFinite(f.dupIndex)) ? Math.floor(f.dupIndex) : -1;
    const target = f.deadline ? (f.deadline - Date.now()) / 1000 : null;
    if (withSec.length > 0) {
      withSec.sort((a, b) => a.sec - b.sec || a.txt.length - b.txt.length);
      const countOk = (typeof f.dupCount !== 'number' || !isFinite(f.dupCount) || Math.floor(f.dupCount) === withSec.length);
      const dupCandidate = (dupIdx >= 0 && dupIdx < withSec.length && countOk) ? withSec[dupIdx] : null;
      if (target === null) {
        if (dupCandidate) return dupCandidate.el;
        if (withSec.length === 1) return withSec[0].el;
      } else {
        const nearTol = 45;
        const scored = withSec.map(c => ({ c: c, diff: Math.abs(c.sec - target) }))
          .sort((a, b) => a.diff - b.diff || a.c.sec - b.c.sec);
        const near = scored[0];
        if (near.diff <= nearTol) {
          const second = scored[1];
          if (!second || (second.diff - near.diff) > 2) return near.c.el;
          if (dupCandidate && Math.abs(dupCandidate.sec - target) <= near.diff + 2) return dupCandidate.el;
          return near.c.el;
        }
        const looseTol = Math.max(120, Math.abs(target) * 0.06 + 30);
        if (dupCandidate && Math.abs(dupCandidate.sec - target) <= looseTol) return dupCandidate.el;
        if (withSec.length === 1 && Math.abs(withSec[0].sec - target) <= looseTol) return withSec[0].el;
        // 偏离目标太远时不猜行，交给上层重试/提示未找到，避免高亮错行
        return null;
      }
    }
    return cands[0].el;
  }

  function highlightItem(f) {
    try {
      ensureFocusStyle();
      const el = findRowForItem(f);
      if (!el) { log('focus target not found in DOM', f && f.name); return false; }
      if (focusEl && focusEl !== el) clearFocusVisual(focusEl);
      focusEl = el;
      applyFocusVisual(el);
      scrollRowIntoView(el, true);
      if (focusTimer) clearTimeout(focusTimer);
      stopFocusHold();
      // 页面每秒刷新倒计时时可能重建行节点/清掉 class，持续 20 秒内自动补回高亮
      focusHoldTimer = setInterval(function () {
        if (!focusEl) return;
        try {
          const connected = (typeof focusEl.isConnected === 'boolean') ? focusEl.isConnected :
            (document.contains ? document.contains(focusEl) : true);
          if (!connected) {
            const newEl = findRowForItem(f);
            if (newEl) {
              clearFocusVisual(focusEl);
              focusEl = newEl;
              applyFocusVisual(newEl);
              scrollRowIntoView(newEl, false);  // 页面重建行时只在目标行跑出视口外才滚回
            }
          } else {
            applyFocusVisual(focusEl);
          }
        } catch (e) {}
      }, 400);
      focusTimer = setTimeout(function () {
        stopFocusHold();
        const cur = focusEl;  // 可能已被页面重建替换成 newEl，必须清当前节点而不是旧闭包节点
        if (cur) { try { clearFocusVisual(cur); } catch (e) {} }
        focusEl = null;
        focusTimer = null;
      }, 20000);
      return true;
    } catch (e) { log('highlight error', e); return false; }
  }

  function tryPendingFocus() {
    pendingFocusTimer = null;
    if (!pendingFocus) return;
    if (pendingFocus.gen !== focusGeneration) { pendingFocus = null; return; }
    const f = pendingFocus.f;
    if (location.pathname.indexOf('/follow') !== 0) {
      noteFocus('ignored-path', f, location.pathname);
      pendingFocus = null;
      return;
    }
    if (now() - pendingFocus.startedAt > 25000) {
      noteFocus('not-found', f, '25秒内未找到目标行');
      pendingFocus = null;
      return;
    }
    if (highlightItem(f)) {
      noteFocus('highlighted', f);
      pendingFocus = null;
      return;
    }
    noteFocus('retrying', f, '等待目标行渲染');
    pendingFocusTimer = setTimeout(tryPendingFocus, 500);
  }

  function doCrossTabNavigate(f, wantTab) {
    try { sessionStorage.setItem(PENDING_FOCUS_KEY, JSON.stringify(f)); } catch (e) {}
    try {
      // 当前不是关注页（如万宝楼购买页/首页）时，直接切到关注页；是关注页则只换 t 分组并保留其它查询参数
      const u = isFollowPage() ? new URL(location.href) : new URL('/follow', location.origin);
      u.searchParams.set('t', wantTab || currentFollowTab());
      u.searchParams.delete('wbl_focus_ts');
      location.href = u.toString();
    } catch (e) {}
  }

  function requestCrossTabNavigate(f, wantTab, gen) {
    if (typeof gen === 'number' && gen !== focusGeneration) return;
    // 多个标签页同时收到同一条高亮指令时，只让一个可见标签执行分组跳转
    const cur = now();
    const nonce = TAB_ID + ':' + cur + ':' + Math.random().toString(36).slice(2);
    let stored = false;
    try {
      const prev = JSON.parse(localStorage.getItem(FOCUS_NAV_LOCK_KEY) || 'null');
      if (prev && prev.ts === f.ts && prev.id && prev.id !== TAB_ID) return;
      localStorage.setItem(FOCUS_NAV_LOCK_KEY, JSON.stringify({ ts: f.ts, id: TAB_ID, nonce: nonce, at: cur }));
      stored = true;
    } catch (e) { stored = false; }
    if (!stored) { doCrossTabNavigate(f, wantTab); return; }
    setTimeout(function () {
      // 等待期间又来了更新的点击：旧导航直接取消，不能把页面切回旧分组
      if (typeof gen === 'number' && gen !== focusGeneration) return;
      try {
        const l = JSON.parse(localStorage.getItem(FOCUS_NAV_LOCK_KEY) || 'null');
        if (!l || l.nonce !== nonce) return;
        if (now() - (l.at || 0) > 5000) return;
        if (document.hidden || document.visibilityState === 'hidden') return;
        doCrossTabNavigate(f, wantTab);
      } catch (e) {
        doCrossTabNavigate(f, wantTab);
      }
    }, 70);
  }

  function navigateUnlessExt(f, wantTab, detail, gen) {
    waitForExtDecision(function (hasExt) {
      // 120ms 等待扩展标记期间若已出现更新点击，旧的跳转回调必须放弃
      if (typeof gen === 'number' && gen !== focusGeneration) return;
      if (hasExt) {
        noteFocus('extension-wait', f, detail);
        return;
      }
      noteFocus('cross-tab-nav', f, wantTab);
      requestCrossTabNavigate(f, wantTab, gen);
    });
  }

  function handleFocus(f, opts) {
    if (!f || !f.ts || f.ts <= lastFocusTs) return;
    if (!isFollowPage()) {
      // 万宝楼其它页面（购买页/首页等）不读关注接口、不上报快照，但收到高亮指令时主动切到对应关注分组
      if (document.hidden || document.visibilityState === 'hidden') {
        noteFocus('hidden-wait', f, location.pathname);
        return;
      }
      if (extHandlesTabs()) {
        noteFocus('extension-wait', f, location.pathname);
        return;
      }
      const ft = Number(f.type);
      const wantTab = MONITOR_TYPES.indexOf(ft) >= 0 ? TYPE_TAB[ft] : 'skin';
      lastFocusTs = f.ts;
      const gen = ++focusGeneration;
      navigateUnlessExt(f, wantTab, location.pathname, gen);
      return;
    }
    // 新开的标签页不处理打开前残留的旧高亮指令（跨分组跳转后由 pendingFocus 恢复；同浏览器新开的标签带 wbl_focus_ts）
    const allowUrlFocus = URL_FOCUS_TS && Number(f.ts) === Number(URL_FOCUS_TS);
    if (!(opts && opts.fromPending) && !allowUrlFocus && f.ts < BOOT_AT - 1200) {
      noteFocus('ignored-old', f, '页面打开前的旧指令');
      return;
    }
    // 点的商品属于其他关注分组时，自动切到对应关注页（角色 / 外观 / 家园蓝图）再高亮
    const ft = Number(f.type);
    if (MONITOR_TYPES.indexOf(ft) >= 0) {
      const wantTab = TYPE_TAB[ft];
      const curTab = currentFollowTab();
      if (wantTab && wantTab !== curTab) {
        // 后台/隐藏标签不跳转；留给当前可见标签处理，等它重新可见时再轮询也是同一条指令
        if (document.hidden || document.visibilityState === 'hidden') {
          noteFocus('hidden-wait', f, wantTab);
          return;
        }
        if (extHandlesTabs()) {
          noteFocus('extension-wait', f, wantTab);
          return;
        }
        lastFocusTs = f.ts;
        const gen = ++focusGeneration;
        navigateUnlessExt(f, wantTab, wantTab, gen);
        return;
      }
    }
    lastFocusTs = f.ts;
    focusGeneration++;
    noteFocus('received', f);
    stopFocusHold();
    if (focusEl) { clearFocusVisual(focusEl); focusEl = null; }
    if (focusTimer) { clearTimeout(focusTimer); focusTimer = null; }
    if (pendingFocusTimer) { clearTimeout(pendingFocusTimer); pendingFocusTimer = null; }
    pendingFocus = { f: f, startedAt: now(), gen: focusGeneration };
    tryPendingFocus();
  }

  function handleBridgeResp(resp) {
    if (!resp || !resp.focus) return;
    handleFocus(resp.focus);
  }

  // 非主标签页不会上报快照，单独轮询高亮指令；刚打开的新标签页也能在列表渲染后补高亮
  function pollFocus() {
    if (focusPolling) return;
    // 关注页与万宝楼其它页面都轮询高亮指令；非关注页收到后只负责跳到对应关注页，不做其它监控
    if (document.hidden || document.visibilityState === 'hidden') return;  // 隐藏标签不轮询，避免多个标签抢指令
    focusPolling = true;
    const url = BRIDGE + '/api/focus';
    const done = function (status, text) {
      focusPolling = false;
      if (status !== 200) return;
      try {
        const d = JSON.parse(text);
        if (d && d.focus) handleFocus(d.focus);
      } catch (e) {}
    };
    if (typeof GM_xmlhttpRequest === 'function') {
      try {
        GM_xmlhttpRequest({
          method: 'GET', url: url, timeout: 3000,
          onload: r => done(r.status, r.responseText),
          onerror: () => { focusPolling = false; },
          ontimeout: () => { focusPolling = false; },
        });
        return;
      } catch (e) { focusPolling = false; }
    }
    try {
      fetch(url, { cache: 'no-store', mode: 'cors' })
        .then(r => r.text().then(t => done(r.status, t)))
        .catch(() => { focusPolling = false; });
    } catch (e) { focusPolling = false; }
  }

  // ---------------- 上报到桌面桥 ----------------
  function sendSnapshot(snap) {
    if (snapshotInFlight) {
      // 上一份还没回来：只保留最新快照，等它在途请求结束后立刻补发，避免并发请求乱序覆盖
      queuedSnapshot = snap;
      return;
    }
    let body;
    try { body = JSON.stringify(snap); } catch (e) { return; }
    snapshotInFlight = true;
    if (body === lastPayloadStr) { /* 内容没变也照发，作为心跳 */ }
    lastPayloadStr = body;
    const url = BRIDGE + '/api/snapshot';
    let finished = false;
    let fallbackStarted = false;
    function finishSend(status, text) {
      if (finished) return;
      finished = true;
      bridgeOk = (status === 200);
      updateBadge();
      if (status === 200 && text) {
        try { handleBridgeResp(JSON.parse(text)); } catch (e) {}
      }
      snapshotInFlight = false;
      if (queuedSnapshot) {
        const next = queuedSnapshot;
        queuedSnapshot = null;
        sendSnapshot(next);
      }
    }
    const fallbackFetch = () => {
      if (fallbackStarted || finished) return;
      fallbackStarted = true;
      try {
        let ctl = null, timer = null;
        if (window.AbortController) {
          ctl = new window.AbortController();
          timer = setTimeout(function () { try { ctl.abort(); } catch (e) {} }, 4500);
        }
        const clearTimer = () => { if (timer) { clearTimeout(timer); timer = null; } };
        fetch(url, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body, mode: 'cors', keepalive: true,
          signal: ctl ? ctl.signal : undefined,
        }).then(r => r.text().then(
          t => { clearTimer(); finishSend(r.status, t); },
          () => { clearTimer(); finishSend(r.status, ''); }
        ), () => { clearTimer(); finishSend(0, ''); });
      } catch (e) { finishSend(0, ''); }
    };
    if (typeof GM_xmlhttpRequest === 'function') {
      try {
        GM_xmlhttpRequest({
          method: 'POST', url: url, headers: { 'Content-Type': 'application/json' }, data: body, timeout: 4000,
          onload: r => finishSend(r.status, r.responseText),
          onerror: () => { bridgeOk = false; updateBadge(); fallbackFetch(); },
          ontimeout: () => finishSend(0, ''),
          onabort: () => finishSend(0, ''),
        });
        return;
      } catch (e) { fallbackFetch(); return; }
    }
    fallbackFetch();
  }

  // ---------------- 页面角落状态徽标 ----------------
  function ensureBadge() {
    if (badgeEl || !document.body) return;
    try {
      badgeEl = document.createElement('div');
      badgeEl.id = 'wbl-mon-badge';
      // 贴近万宝楼原网页的浅色青灰风格：白底、细青灰描边、同款系统字体
      badgeEl.style.cssText = 'position:fixed;left:12px;bottom:12px;z-index:2147483000;padding:5px 10px;border-radius:4px;border:1px solid rgba(37,81,93,.22);font:12px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums;background:rgba(255,255,255,.94);color:#315766;pointer-events:none;box-shadow:0 2px 10px rgba(37,81,93,.14);backdrop-filter:blur(4px)';
      badgeEl.textContent = '万宝楼监控：连接中…';
      document.body.appendChild(badgeEl);
    } catch (e) {}
  }

  function updateBadge() {
    ensureBadge();
    if (!badgeEl) return;
    if (!isLeaderTab) {
      badgeEl.style.color = '#5b6b76';
      badgeEl.textContent = '万宝楼监控：副标签，由另一标签页上报';
      return;
    }
    if (bridgeOk === true) {
      const n = lastRes && lastRes.ok ? lastRes.items.filter(i => i.state === 2 || i.state === 3 || i.state === 5).length : 0;
      const age = lastResAt ? (now() - lastResAt) : 0;
      if (lastRes && lastRes.ok && age > STALE_MS) {
        badgeEl.style.color = '#9a5b00';
        badgeEl.textContent = '万宝楼监控：已连接，数据陈旧（' + Math.round(age / 1000) + ' 秒未更新）';
      } else {
        badgeEl.style.color = '#0f7a46';
        badgeEl.textContent = '万宝楼监控：已连接，盯盘中 ' + n + ' 项';
      }
    } else if (bridgeOk === false) {
      badgeEl.style.color = '#c62828';
      badgeEl.textContent = '万宝楼监控：未连接，请启动桌面小组件';
    }
  }

  // ---------------- 网页端所有倒计时：在倒计时下方显示具体日期/时间 ----------------
  let openTimeInited = false;
  let openTimeTimer = null;
  let openTimeObserver = null;
  let openTimeDebounce = null;
  const countdownAnchors = new WeakMap();  // span -> { seed, target (ms), src, seenAt }
  const countdownStyleBackup = new WeakMap(); // span -> 注入前父容器/自身的行内样式
  const noteAnchorSpan = new WeakMap();    // 注入的时间标签 -> 对应倒计时 span
  const noteDetailHost = new WeakMap();    // 详情弹窗绝对定位时间标签 -> 被设为 relative 的容器
  const detailHostBackup = new WeakMap();  // 详情弹窗容器 -> 注入前的 position 原值

  function parseCountdownText(text) {
    const raw = String(text || '').replace(/：/g, ':');
    const t = raw.replace(/\s+/g, '');
    if (!t) return null;
    // 中文倒计时：X天X时X分X秒 / X时X分X秒 / X时X分 / X分X秒（兼容 小时）
    let m = t.match(/^(?:(\d{1,3})(?:天|日))?(?:(\d{1,3})(?:时|小时))?(?:(\d{1,2})分)?(?:(\d{1,2})秒)?$/);
    if (m && (m[1] !== undefined || m[2] !== undefined || m[3] !== undefined || m[4] !== undefined)) {
      return {
        sec: (Number(m[1] || 0) * 86400) + (Number(m[2] || 0) * 3600) + (Number(m[3] || 0) * 60) + Number(m[4] || 0),
        hasSec: m[4] !== undefined,
      };
    }
    // 万宝楼共享倒计时组件的非中文格式：HH:MM:SS / MM:SS
    m = t.match(/^(\d{1,3}):(\d{2})(?::(\d{2}))?$/);
    if (m) {
      if (m[3] !== undefined) return { sec: Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]), hasSec: true };
      return { sec: Number(m[1]) * 60 + Number(m[2]), hasSec: true };
    }
    return null;
  }

  function getCountdownSeed(span) {
    try {
      const a = span.getAttribute && span.getAttribute('seed');
      if (a !== null && a !== undefined && String(a).trim() !== '' && isFinite(Number(a))) return Number(a);
    } catch (e) {}
    try {
      const keys = Object.keys(span);
      for (const k of keys) {
        if (k.indexOf('__reactProps$') === 0) {
          const p = span[k];
          if (p && p.seed !== undefined && p.seed !== null && isFinite(Number(p.seed))) return Number(p.seed);
        }
        if (k.indexOf('__reactFiber$') === 0) {
          let f = span[k];
          for (let i = 0; i < 8 && f; i++, f = f.return) {
            const p = f.memoizedProps;
            if (p && p.seed !== undefined && p.seed !== null && isFinite(Number(p.seed))) return Number(p.seed);
          }
        }
      }
    } catch (e) {}
    return null;
  }

  function isPublicCountdownRow(span) {
    let p = span.parentElement;
    const cache = publicRowCache;
    for (let depth = 0; p && depth < 7; depth++, p = p.parentElement) {
      let cls = '';
      if (cache) {
        try { cls = cache.get(p) || ''; } catch (e) {}
      }
      if (!cls) {
        let raw = '';
        try { raw = p.textContent || p.innerText || ''; } catch (e) {}
        if (!raw) {
          if (cache) { try { cache.set(p, 'empty'); } catch (e) {} }
          return false;
        }
        // 长度上限放在最前：避免对包住整页/整张列表的祖先容器做全量文本扫描
        if (raw.length > 700) {
          if (cache) { try { cache.set(p, 'tolong'); } catch (e) {} }
          return false;
        }
        const t = raw.replace(/\s+/g, ' ').trim();
        const hasPub = t.indexOf('公示期') >= 0;
        const hasOn = t.indexOf('在售期') >= 0;
        // 同时包含“公示期”和“在售期”说明这一层已经包住多行/筛选栏等多个状态，无法据此判断当前行；
        // 再向上找祖先只会包含更多文本（必然也同时含这两个词），不可能找到单关键词祖先，直接按无法判断处理。
        cls = (hasPub && hasOn) ? 'mixed' : (hasPub ? 'pub' : (hasOn ? 'on' : 'none'));
        if (cache) { try { cache.set(p, cls); } catch (e) {} }
      }
      if (cls === 'pub') return true;
      if (cls === 'on' || cls === 'mixed' || cls === 'empty' || cls === 'tolong') return false;
    }
    return false;
  }

  function isLikelyCountdown(span, seed) {
    if (seed !== null) return true;
    const raw = String(span.textContent || '');
    const compact = raw.replace(/：/g, ':').replace(/\s+/g, '');
    // 纯冒号格式（如 09:30）没有组件 seed 时无法区分倒计时和普通时刻，不猜
    if (/^[-—–:0-9]+$/.test(compact)) return false;
    if (isPublicCountdownRow(span)) return true;
    let p = span.parentElement;
    for (let depth = 0; p && depth < 3; depth++, p = p.parentElement) {
      let t = '';
      try { t = (p.textContent || p.innerText || '').replace(/\s+/g, ''); } catch (e) {}
      if (!t || t.length > 160) continue;
      if (/剩余|倒计时|还有|距离|距.{0,6}(?:开抢|结束|下架|截止|失效)/.test(t)) return true;
    }
    // 没有 seed、也不在公示期行或倒计时语境里的普通“10 秒”文案不当作倒计时
    if (/^\d+\s*秒$/.test(compact)) return false;
    return false;
  }

  function isColumnFlexParent(parent) {
    try {
      if (parent) {
        let win = (typeof window !== 'undefined') ? window : null;
        try {
          if (typeof unsafeWindow !== 'undefined' && unsafeWindow && typeof unsafeWindow.getComputedStyle === 'function') win = unsafeWindow;
        } catch (e) {}
        if (win && typeof win.getComputedStyle === 'function') {
          const cs = win.getComputedStyle(parent);
          if (cs && /^column/.test(String(cs.flexDirection || ''))) return true;
        }
      }
      if (parent && parent.style && /^column/.test(String(parent.style.flexDirection || ''))) return true;
    } catch (e) {}
    return false;
  }

  function getWinForStyle() {
    let win = (typeof window !== 'undefined') ? window : null;
    try {
      if (typeof unsafeWindow !== 'undefined' && unsafeWindow && typeof unsafeWindow.getComputedStyle === 'function') win = unsafeWindow;
    } catch (e) {}
    return win;
  }

  function isInlineDisplay(el) {
    if (!el) return false;
    let display = '';
    try {
      const win = getWinForStyle();
      if (win && typeof win.getComputedStyle === 'function') {
        const cs = win.getComputedStyle(el);
        if (cs && cs.display) display = String(cs.display).toLowerCase();
      }
    } catch (e) {}
    if (!display && el.style && el.style.display) display = String(el.style.display).toLowerCase();
    if (display) return display === 'inline';
    // 无 getComputedStyle 时按标签兜底（测试环境与极旧浏览器）
    const tag = String(el.tagName || '').toUpperCase();
    return /^(SPAN|A|B|I|EM|STRONG|SMALL|SUB|SUP|CODE|LABEL)$/.test(tag);
  }

  // 详情弹窗（商品详情/角色详情）的倒计时结构是：
  // <div style="text-align:right"><span class="lh36">剩余<span>10时29分</span>可购买</span></div>
  // 直接往内层 inline span 后塞 block div 会把“可购买”挤到下一行，并让日期在整列里居中偏移。
  // 往上找到非 inline 的行容器，把日期插到整行之后；普通行/列仍保留原来的 span 后插入方式。
  function getCountdownInsertion(span) {
    let anchor = span;
    let p = span && span.parentElement;
    for (let depth = 0; p && depth < 4 && isInlineDisplay(p); depth++) {
      anchor = p;
      p = p.parentElement;
    }
    if (anchor !== span && p && p !== document.body && p !== document.documentElement) {
      return { anchor: anchor, host: p, climbed: true };
    }
    return { anchor: span, host: span && span.parentElement, climbed: false };
  }

  function getCountdownNoteAlign(anchor) {
    let ta = '';
    try {
      const win = getWinForStyle();
      if (win && typeof win.getComputedStyle === 'function' && anchor) {
        const cs = win.getComputedStyle(anchor);
        if (cs && cs.textAlign) ta = String(cs.textAlign).toLowerCase();
      }
    } catch (e) {}
    if (!ta) {
      try {
        let el = anchor;
        for (let depth = 0; el && depth < 6 && !ta; depth++, el = el.parentElement) {
          if (el.style && el.style.textAlign) ta = String(el.style.textAlign).toLowerCase();
        }
      } catch (e) {}
    }
    if (ta === 'right' || ta === 'end' || ta === '-webkit-right') return 'right';
    if (ta === 'center' || ta === '-webkit-center') return 'center';
    if (ta === 'left' || ta === 'start') return 'left';
    return 'left';
  }

  function applyCountdownLayout(span) {
    try {
      const parent = span.parentElement;
      if (!countdownStyleBackup.has(span)) {
        const rec = { parent: parent, parentStyle: null, spanStyle: null };
        if (parent && parent.style) {
          rec.parentStyle = {
            flexWrap: parent.style.flexWrap || '',
            alignContent: parent.style.alignContent || '',
            rowGap: parent.style.rowGap || '',
          };
        }
        if (span.style) {
          rec.spanStyle = {
            whiteSpace: span.style.whiteSpace || '',
            flex: span.style.flex || '',
          };
        }
        countdownStyleBackup.set(span, rec);
      }
      // 购买外观页的剩余时间列是横向 flex（row），需要允许换行才能把新时间放到倒计时正下方；
      // 买角色页的 roleItemColumn 本身就是纵向 flex（column），再设 flex-wrap:wrap 会把日期挤到右侧新列。
      const column = isColumnFlexParent(parent);
      if (parent && parent.style) {
        parent.style.flexWrap = column ? 'nowrap' : 'wrap';
        parent.style.alignContent = 'center';
        parent.style.rowGap = '1px';
      }
      if (span.style) {
        span.style.whiteSpace = 'nowrap';
        span.style.flex = '0 0 auto';
      }
    } catch (e) {}
  }

  function restoreCountdownLayout(span) {
    const rec = countdownStyleBackup.get(span);
    if (!rec) return;
    try {
      if (rec.parent && rec.parent.style && rec.parentStyle) {
        rec.parent.style.flexWrap = rec.parentStyle.flexWrap;
        rec.parent.style.alignContent = rec.parentStyle.alignContent;
        rec.parent.style.rowGap = rec.parentStyle.rowGap;
      }
      if (span.style && rec.spanStyle) {
        span.style.whiteSpace = rec.spanStyle.whiteSpace;
        span.style.flex = rec.spanStyle.flex;
      }
    } catch (e) {}
    countdownStyleBackup.delete(span);
  }

  function prepareDetailHost(host) {
    if (!host || !host.style) return;
    if (!detailHostBackup.has(host)) {
      let value = '';
      let priority = '';
      try {
        value = host.style.getPropertyValue ? host.style.getPropertyValue('position') : (host.style.position || '');
        priority = host.style.getPropertyPriority ? host.style.getPropertyPriority('position') : '';
      } catch (e) {}
      detailHostBackup.set(host, { value: value, priority: priority });
    }
    try {
      if (host.style.setProperty) host.style.setProperty('position', 'relative', '');
      else host.style.position = 'relative';
    } catch (e) {}
  }

  function restoreDetailHost(host, keepWhenOtherNoteExists) {
    if (!host) return;
    const rec = detailHostBackup.get(host);
    if (!rec) return;
    if (typeof keepWhenOtherNoteExists === 'function' && keepWhenOtherNoteExists()) return;
    try {
      if (rec.value) {
        if (host.style.setProperty) host.style.setProperty('position', rec.value, rec.priority || '');
        else host.style.position = rec.value;
      } else {
        if (host.style.removeProperty) host.style.removeProperty('position');
        else host.style.position = '';
      }
    } catch (e) {}
    detailHostBackup.delete(host);
  }

  function isDetailInlineStatus(ins) {
    if (!ins || !ins.climbed || !ins.host) return false;
    let anchorTxt = '';
    let hostTxt = '';
    try { anchorTxt = (ins.anchor && (ins.anchor.innerText || ins.anchor.textContent)) || ''; } catch (e) {}
    try { hostTxt = (ins.host && (ins.host.innerText || ins.host.textContent)) || ''; } catch (e) {}
    if (/(可购买|可抢购|立即购买)/.test(anchorTxt)) return true;
    if (hostTxt.length <= 300 && /(商品价格|商品编号)/.test(hostTxt)) return true;
    return false;
  }

  function removeOpenTimeNote(note) {
    const span = noteAnchorSpan.get(note);
    const detailHost = noteDetailHost.get(note) || null;
    if (span) restoreCountdownLayout(span);
    try { noteAnchorSpan.delete(note); } catch (e) {}
    try { noteDetailHost.delete(note); } catch (e) {}
    try { note.remove(); } catch (e) {}
    if (detailHost) {
      let hasOther = false;
      try {
        if (detailHost.querySelectorAll) {
          const others = Array.from(detailHost.querySelectorAll('.wbl-mon-open-time'));
          hasOther = others.some(function (n) { return n !== note && n.parentElement === detailHost; });
        }
      } catch (e) {}
      restoreDetailHost(detailHost, function () { return hasOther; });
    }
  }

  function anchorCountdownTarget(span, parsed, nowMs, seed) {
    if (seed === undefined) seed = getCountdownSeed(span);
    const prev = countdownAnchors.get(span);
    if (prev && prev.seed === seed && (seed !== null || !parsed.hasSec)) return prev;
    let target = null;
    let src = 'seed';
    if (parsed.hasSec) {
      target = nowMs + parsed.sec * 1000;
      src = 'text-sec';
    } else if (seed !== null && isFinite(seed) && seed >= 0) {
      target = nowMs + seed * 1000;
      src = 'seed';
    } else {
      // 拿不到组件 seed 时只能用“XX时XX分”估算：补 30 秒抵消整分截断
      target = nowMs + (parsed.sec + 30) * 1000;
      src = 'text-min';
    }
    const rec = { seed: seed, target: target, src: src, seenAt: nowMs };
    countdownAnchors.set(span, rec);
    return rec;
  }

  function fmtOpenTime(ts) {
    const d = new Date(ts);
    if (!isFinite(d.getTime())) return '';
    const p2 = n => String(n).padStart(2, '0');
    const nowD = new Date();
    const y = d.getFullYear() !== nowD.getFullYear() ? d.getFullYear() + '年' : '';
    return y + (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + p2(d.getHours()) + ':' + p2(d.getMinutes());
  }

  function fmtOpenTimeFull(ts) {
    const d = new Date(ts);
    if (!isFinite(d.getTime())) return '';
    const p2 = n => String(n).padStart(2, '0');
    return d.getFullYear() + '-' + p2(d.getMonth() + 1) + '-' + p2(d.getDate()) + ' ' +
      p2(d.getHours()) + ':' + p2(d.getMinutes()) + ':' + p2(d.getSeconds());
  }

  function fmtOpenTimeCompact(ts) {
    const d = new Date(ts);
    if (!isFinite(d.getTime())) return '';
    const p2 = n => String(n).padStart(2, '0');
    return p2(d.getMonth() + 1) + '-' + p2(d.getDate()) + ' ' + p2(d.getHours()) + ':' + p2(d.getMinutes());
  }

  function scanOpenTimeLabels() {
    try {
      if (document.hidden || document.visibilityState === 'hidden') return;
    } catch (e) {}
    publicRowCache = (typeof WeakMap !== 'undefined') ? new WeakMap() : null;
    let notes = [];
    try { notes = Array.from(document.querySelectorAll('.wbl-mon-open-time')); } catch (e) {}
    let spans = [];
    try { spans = Array.from(document.querySelectorAll('span')); } catch (e) {}
    const noteBySpan = new Map();
    notes.forEach(n => {
      try {
        const s = noteAnchorSpan.get(n);
        if (s) noteBySpan.set(s, n);
      } catch (e) {}
    });
    const nowMs = now();
    const seen = new Set();
    spans.forEach(span => {
      try {
        if (span.classList && span.classList.contains('wbl-mon-open-time')) return;
        if (span.closest && span.closest('#wbl-mon-badge, .wbl-mon-open-time')) return;
      } catch (e) {}
      if (span.children && span.children.length) return;
      const txt = (span.textContent || '').trim();
      if (!txt || txt.length > 28) return;
      const parsed = parseCountdownText(txt);
      if (!parsed || parsed.sec <= 0) return;
      const seed = getCountdownSeed(span);
      if (!isLikelyCountdown(span, seed)) return;
      const rec = anchorCountdownTarget(span, parsed, nowMs, seed);
      if (!rec || !isFinite(rec.target)) return;
      const label = fmtOpenTime(rec.target);
      if (!label) return;
      const ins = getCountdownInsertion(span);
      const detailInline = isDetailInlineStatus(ins);
      let note = noteBySpan.get(span) || null;
      let shownLabel = label;
      if (detailInline) {
        // 详情弹窗右侧状态行（“剩余XX可购买”）高度固定，额外占一行会把下方购买按钮挤到页签栏甚至可视区外。
        // 这里把日期做成绝对定位的小标签，放在状态行左侧空白处：不占文档流，不改变行高，不挤按钮。
        if (countdownStyleBackup.has(span)) restoreCountdownLayout(span);
        if (note && note.parentElement !== ins.host) {
          removeOpenTimeNote(note);
          note = null;
        }
        if (!note) {
          note = document.createElement('div');
          note.className = 'wbl-mon-open-time';
          try {
            if (ins.host && ins.host.appendChild) ins.host.appendChild(note);
            else if (ins.anchor && ins.anchor.insertAdjacentElement) ins.anchor.insertAdjacentElement('afterend', note);
            else return;
          } catch (e) { return; }
        }
        prepareDetailHost(ins.host);
        noteDetailHost.set(note, ins.host);
        if (note.style) {
          note.style.cssText = 'position:absolute;left:0;top:50%;transform:translateY(-50%);display:block;width:auto;max-width:48%;height:auto;box-sizing:border-box;margin:0;padding:0;font-family:inherit;font-size:11px;font-variant-numeric:tabular-nums;line-height:1.2;color:#c2410c;font-weight:600;white-space:nowrap;text-align:left;overflow:hidden;text-overflow:ellipsis;pointer-events:none;';
        }
        shownLabel = fmtOpenTimeCompact(rec.target) || label;
      } else if (!ins.climbed) {
        if (note && noteDetailHost.has(note)) {
          removeOpenTimeNote(note);
          note = null;
        }
        applyCountdownLayout(span);
        if (note && span.nextElementSibling !== note) {
          removeOpenTimeNote(note);
          note = null;
        }
        if (!note) {
          note = document.createElement('div');
          note.className = 'wbl-mon-open-time';
          // flex-basis 必须为 auto：纵向 flex 容器里 flex-basis:100% 代表高度 100%，会把日期撑成整行高并挤到旁边
          note.style.cssText = 'display:block;flex:0 0 auto;width:100%;max-width:100%;height:auto;box-sizing:border-box;margin:0;padding:0;font-family:inherit;font-size:11px;font-variant-numeric:tabular-nums;line-height:1.35;color:#c2410c;font-weight:600;white-space:nowrap;text-align:center;';
          try { span.insertAdjacentElement('afterend', note); }
          catch (e) {
            try { span.parentElement.appendChild(note); } catch (e2) { return; }
          }
        } else if (note.style) {
          // 兼容旧版脚本在同页留下的标签（旧样式是 flex:0 0 100%）
          if (note.style.flex !== '0 0 auto') note.style.flex = '0 0 auto';
          if (note.style.width !== '100%') note.style.width = '100%';
          if (note.style.height !== 'auto') note.style.height = 'auto';
          if (note.style.textAlign !== 'center') note.style.textAlign = 'center';
        }
      } else {
        // 其它嵌套 inline 倒计时（非详情状态行）：保留整行下方的块级布局
        if (note && noteDetailHost.has(note)) {
          removeOpenTimeNote(note);
          note = null;
        }
        if (countdownStyleBackup.has(span)) restoreCountdownLayout(span);
        if (note && ins.anchor.nextElementSibling !== note) {
          removeOpenTimeNote(note);
          note = null;
        }
        if (!note) {
          note = document.createElement('div');
          note.className = 'wbl-mon-open-time';
          try { ins.anchor.insertAdjacentElement('afterend', note); }
          catch (e) {
            try { ins.host.appendChild(note); } catch (e2) { return; }
          }
        }
        if (note.style) {
          const align = getCountdownNoteAlign(ins.anchor);
          note.style.cssText = 'display:block;flex:0 0 auto;width:100%;max-width:100%;height:auto;box-sizing:border-box;margin:0;padding:0;font-family:inherit;font-size:11px;font-variant-numeric:tabular-nums;line-height:1.35;color:#c2410c;font-weight:600;white-space:nowrap;text-align:' + align + ';';
        }
      }
      noteAnchorSpan.set(note, span);
      if (note.textContent !== shownLabel) note.textContent = shownLabel;
      const title = (isPublicCountdownRow(span) ? '开抢时间：' : '截止时间：') + fmtOpenTimeFull(rec.target);
      if (note.title !== title) note.title = title;
      try { note.setAttribute('data-wbl-open-ts', String(Math.round(rec.target))); } catch (e) {}
      seen.add(note);
    });
    notes.forEach(n => { if (!seen.has(n)) removeOpenTimeNote(n); });
    publicRowCache = null;
  }

  function initOpenTimeLabels() {
    if (openTimeInited) return;
    openTimeInited = true;
    scanOpenTimeLabels();
    try {
      if (typeof MutationObserver !== 'undefined' && document.documentElement) {
        openTimeObserver = new MutationObserver(function () {
          if (openTimeDebounce) return;
          openTimeDebounce = setTimeout(function () {
            openTimeDebounce = null;
            scanOpenTimeLabels();
          }, 220);
        });
        openTimeObserver.observe(document.documentElement, { childList: true, subtree: true, characterData: true });
      }
    } catch (e) {}
    openTimeTimer = setInterval(scanOpenTimeLabels, 1000);
  }

  // JSONP 用 <script> 加载，onerror 无法区分网络故障与 HTTP 401；
  // 失败时探测一次状态码（优先 GM_xmlhttpRequest 绕过跨域限制），若确为 401 则按登录失效处理。
  function probeApiLoginStatus(url) {
    return new Promise(function (resolve) {
      if (typeof GM_xmlhttpRequest === 'function') {
        try {
          GM_xmlhttpRequest({
            method: 'GET', url: url, timeout: 4000,
            onload: r => resolve(!!(r && r.status === 401)),
            onerror: () => resolve(false),
            ontimeout: () => resolve(false),
          });
          return;
        } catch (e) {}
      }
      try {
        fetch(url, { method: 'GET', cache: 'no-store', credentials: 'include', mode: 'cors' })
          .then(r => resolve(!!(r && r.status === 401)))
          .catch(() => resolve(false));
      } catch (e) { resolve(false); }
    });
  }

  // ---------------- 轮询 ----------------
  async function pollOnce() {
    if (polling) return;
    polling = true;
    lastPollAt = now();
    try {
      const json = await jsonp(apiUrl('/api/passport/follow/list'));
      const res = parseFollowPayload(json);
      if (res.ok) {
        lastRes = res;
        lastResAt = now();
        apiLogin = { ok: true };
        lastError = '';
      } else {
        lastError = res.msg || ('接口返回 code ' + res.code);
        if (isLoginExpiredResult(res)) {
          apiLogin = { ok: false, code: res.code, msg: res.msg || '请先登录' };
          lastRes = null;
        }
        // 其它接口错误（限流/维护/服务异常等）不改登录态、不丢 lastRes：
        // 保留上一次锚点继续倒计时，并在超过 STALE_MS 后标记数据陈旧。
      }
    } catch (e) {
      lastError = String((e && e.message) || e);
      try {
        const unauth = await probeApiLoginStatus(apiUrl('/api/passport/follow/list'));
        if (unauth) {
          lastError = '接口返回 HTTP 401 未授权';
          apiLogin = { ok: false, code: 401, msg: '请先登录' };
          lastRes = null;
        }
      } catch (e2) {}
    } finally {
      polling = false;
    }
  }

  // ---------------- 多标签选主：只让一个万宝楼标签页轮询并上报 ----------------
  let claimPending = false;
  function readLeader() {
    try { return JSON.parse(localStorage.getItem(LEADER_KEY) || 'null'); } catch (e) { return null; }
  }
  function tryBecomeLeader() {
    const cur = now();
    const l = readLeader();
    if (l && l.id === TAB_ID) {
      isLeaderTab = true;
      claimPending = false;
      try { localStorage.setItem(LEADER_KEY, JSON.stringify({ id: TAB_ID, ts: cur })); } catch (e) {}
      return true;
    }
    if (l && l.ts && (cur - l.ts) <= 3500) {
      isLeaderTab = false;
      return false;
    }
    if (!claimPending) {
      // 租约过期（常见于后台标签被浏览器一起节流）：随机退避 + 写入后确认，避免同时醒来时两个标签都自认主标签
      isLeaderTab = false;
      claimPending = true;
      const delay = 120 + Math.floor(Math.random() * 520);
      const nonce = TAB_ID + ':' + cur + ':' + Math.random().toString(36).slice(2);
      setTimeout(function () {
        try {
          const cur2 = now();
          const l2 = readLeader();
          if (l2 && l2.id !== TAB_ID && l2.ts && (cur2 - l2.ts) <= 3500) {
            claimPending = false;
            return;
          }
          let writeOk = true;
          try { localStorage.setItem(LEADER_KEY, JSON.stringify({ id: TAB_ID, ts: cur2, nonce: nonce })); } catch (e) { writeOk = false; }
          if (!writeOk) {
            claimPending = false;
            isLeaderTab = true;
            updateBadge();
            leaderTick();
            return;
          }
          setTimeout(function () {
            let won = false;
            try {
              const l3 = readLeader();
              won = !!(l3 && l3.id === TAB_ID && l3.nonce === nonce);
            } catch (e) {}
            claimPending = false;
            isLeaderTab = won;
            updateBadge();
            if (isLeaderTab) leaderTick();
          }, 70 + Math.floor(Math.random() * 90));
        } catch (e) {
          claimPending = false;
        }
      }, delay);
    }
    return false;
  }
  function releaseLeader() {
    isLeaderTab = false;
    claimPending = false;
    try {
      const l = readLeader();
      if (l && l.id === TAB_ID) localStorage.removeItem(LEADER_KEY);
    } catch (e) {}
  }

  let lastPollDoneAt = 0;
  let lastHeartbeatAt = 0;
  let followModeActive = false;
  let pendingRestorePending = false;

  function enterFollowModeIfNeeded() {
    if (followModeActive) return;
    followModeActive = true;
    ensureBadge();
    updateBadge();
    // 如果刚才是为了高亮其他分组的商品而切到当前关注页，进入关注页后补做高亮（只补一次）
    if (!pendingRestorePending) {
      pendingRestorePending = true;
      try {
        const pf = JSON.parse(sessionStorage.getItem(PENDING_FOCUS_KEY) || 'null');
        if (pf) {
          sessionStorage.removeItem(PENDING_FOCUS_KEY);
          handleFocus(pf, { fromPending: true });
        }
      } catch (e) {}
    }
  }

  async function leaderTick() {
    if (!isFollowPage()) {
      // SPA 切到其它页面后立即让出主标签，避免拿非关注页数据触发登录失效误报并弹出小组件
      followModeActive = false;
      pendingRestorePending = false;
      if (isLeaderTab) releaseLeader();
      initOpenTimeLabels();
      return;
    }
    enterFollowModeIfNeeded();
    if (!tryBecomeLeader()) { updateBadge(); return; }
    if (polling) return;
    const cur = now();
    try {
      if (!lastPollDoneAt || (cur - lastPollDoneAt) >= POLL_MS) {
        await pollOnce();
        lastPollDoneAt = now();
        sendSnapshot(buildSnapshot());
        lastHeartbeatAt = lastPollDoneAt;
        updateBadge();
      } else if ((cur - lastHeartbeatAt) >= HEARTBEAT_MS) {
        sendSnapshot(buildSnapshot());
        lastHeartbeatAt = cur;
        updateBadge();
      }
    } catch (e) { log('tick error', e); }
  }

  function boot() {
    log('userscript started on', location.href);
    // 网页端所有页面只要有倒计时，都在倒计时下方补一条具体日期/时间
    initOpenTimeLabels();
    // 非关注页启动时也只跑的轻量轮询：leaderTick 内部会跳过关注接口/快照；
    // 若之后通过 SPA 无刷新路由进入 /follow，下一次 tick 会自动进入关注模式（选主、上报、恢复高亮）。
    setInterval(leaderTick, 1000);
    leaderTick();
    setInterval(pollFocus, 1000);
    pollFocus();
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) { pollFocus(); if (isLeaderTab || isFollowPage()) leaderTick(); }
    });
    window.addEventListener('focus', () => { pollFocus(); if (isLeaderTab || isFollowPage()) leaderTick(); });
    window.addEventListener('pagehide', releaseLeader);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, { once: true });
  } else {
    boot();
  }
})();
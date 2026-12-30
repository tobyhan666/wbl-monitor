// 万宝楼关注页切换助手 · 后台 Service Worker
// 作用：持续轮询桌面小组件的 /api/focus 指令；收到后切换并激活本浏览器里已打开的
// 万宝楼关注页标签（不同分组时把该标签导航到 /follow?t=...&wbl_focus_ts=...），由油猴脚本完成高亮。
'use strict';

const DEFAULT_PORT = 17873;
const PORT_MIN = 1024;
const PORT_MAX = 65535;
let bridgePort = DEFAULT_PORT;
let portReady = null;
function normalizePort(v) {
  const n = Number(v);
  return Number.isInteger(n) && n >= PORT_MIN && n <= PORT_MAX ? n : 0;
}
function bridgeBase() { return 'http://127.0.0.1:' + bridgePort; }
function wsUrl() { return 'ws://127.0.0.1:' + bridgePort + '/ws/extension'; }
const POLL_MS = 700;
const KEEPALIVE_ALARM = 'wbl-ext-keepalive';
const EXT_VERSION = chrome.runtime.getManifest().version;
const CLIENT_ID = 'ext_' + Math.random().toString(36).slice(2) + '_' + Date.now().toString(36);
const TYPE_TAB = { 2: 'role', 3: 'skin', 4: 'blueprint' };

const BROWSER = (function () {
  const ua = String((typeof navigator !== 'undefined' && navigator.userAgent) || '');
  if (/Edg\//.test(ua)) return 'Edge';
  if (/OPR\//.test(ua)) return 'Opera';
  if (/Firefox\//.test(ua)) return 'Firefox';
  if (/Chrome\//.test(ua)) return 'Chrome';
  return 'Chromium';
})();

let lastObservedTs = 0;   // 已经看过/已处理过的高亮指令时间戳，避免重复切换同一指令
let processingTs = 0;
let focusGeneration = 0;  // 每次出现更新点击时递增，旧的异步任务据此主动放弃
let polling = false;
let pollTimer = null;
let ws = null;
let wsReconnectTimer = null;

function sleep(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }

function fetchWithTimeout(url, opts, ms) {
  const options = Object.assign({}, opts || {});
  try {
    if (typeof AbortSignal !== 'undefined' && AbortSignal.timeout) options.signal = AbortSignal.timeout(ms || 2500);
  } catch (e) {}
  return fetch(url, options);
}

function isWblUrl(url) {
  return typeof url === 'string' && url.indexOf('https://jx3.seasunwbl.com/') === 0;
}

function isFollowUrl(url) {
  try { return new URL(url).pathname.indexOf('/follow') === 0; } catch (e) { return false; }
}

function currentFollowTab(url) {
  try { return (new URL(url).searchParams.get('t') || 'skin').toLowerCase(); } catch (e) { return 'skin'; }
}

function wantedTab(type) {
  return TYPE_TAB[Number(type)] || 'skin';
}

function buildFollowUrl(f, desiredTab) {
  const u = new URL('/follow', 'https://jx3.seasunwbl.com');
  const tab = desiredTab || wantedTab(f && f.type);
  u.searchParams.set('t', tab);
  const ts = Number(f && f.ts) || 0;
  if (ts > 0) u.searchParams.set('wbl_focus_ts', String(ts));
  return u.toString();
}

async function queryWblTabs() {
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({});
  } catch (e) {
    tabs = [];
  }
  return (tabs || []).filter(t => t && t.id !== undefined && t.id !== null && isWblUrl(t.url));
}

function chooseWblTab(tabs, type, windows) {
  const want = wantedTab(type);
  const focusedIds = new Set((windows || []).filter(w => w && w.focused).map(w => w.id));
  const scored = (tabs || []).map(t => {
    const follow = isFollowUrl(t.url);
    let base;
    if (follow && currentFollowTab(t.url) === want) base = 0;      // 已打开且正好是目标分组：最优先
    else if (follow) base = 100;                                  // 已打开的其它关注分组：次优先
    else base = 200;                                              // 其它万宝楼页面（购买页/首页等）：最后复用
    if (!focusedIds.has(t.windowId)) base += 20;                  // 优先当前聚焦窗口里的标签
    if (!t.active) base += 2;
    return { tab: t, score: base };
  });
  scored.sort((a, b) => a.score - b.score || (a.tab.id - b.tab.id));
  return scored.length ? scored[0].tab : null;
}

async function reportFocus(f, status, detail) {
  await ensureBridgePortLoaded();
  const payload = {
    at: Date.now(),
    ts: Number(f && f.ts) || 0,
    id: (f && f.id !== undefined && f.id !== null) ? String(f.id) : '',
    name: (f && f.name) ? String(f.name) : '',
    status: status || '',
    detail: detail || '',
    source: 'extension',
    tabId: 'extension',
    extVersion: EXT_VERSION,
  };
  try {
    await fetchWithTimeout(bridgeBase() + '/api/focus-report', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }, 1500);
  } catch (e) {}
}

async function claimFocus(ts) {
  await ensureBridgePortLoaded();
  try {
    const r = await fetchWithTimeout(bridgeBase() + '/api/focus-claim', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ts: ts, clientId: CLIENT_ID, browser: BROWSER }),
    }, 1500);
    if (!r.ok) return false;
    const d = await r.json();
    return !!(d && d.claimed);
  } catch (e) {
    return false;
  }
}

async function focusWindow(windowId, wasMinimized) {
  try {
    if (wasMinimized) await chrome.windows.update(windowId, { state: 'normal' });
  } catch (e) {}
  try { await chrome.windows.update(windowId, { focused: true }); } catch (e) {}
}

function isStaleFocus(ts, gen) {
  if (gen === undefined || gen === null) return false;
  return gen !== focusGeneration || ts !== lastObservedTs;
}

async function handleFocus(f, ts, gen) {
  if (isStaleFocus(ts, gen)) return;
  const wblTabs = await queryWblTabs();
  if (isStaleFocus(ts, gen)) return;
  // 本浏览器没有已打开的万宝楼标签：上报给桌面端，由桌面端立即走新开标签兜底
  if (!wblTabs.length) {
    await reportFocus(f, 'extension-no-tab', '当前浏览器没有已打开的万宝楼标签');
    return;
  }

  let windows = [];
  try { windows = await chrome.windows.getAll({ populate: false }); } catch (e) { windows = []; }
  if (isStaleFocus(ts, gen)) return;
  let hasFocused = (windows || []).some(w => w && w.focused);
  if (!hasFocused) {
    // 桌面端可能刚把目标浏览器窗口拉到前台；稍等后优先让聚焦中的浏览器扩展接管，
    // 若 1 秒后仍无浏览器聚焦（例如窗口标题没带“万宝楼”导致选错窗口），再竞争接管并自行聚焦。
    await sleep(1000);
    if (isStaleFocus(ts, gen)) return;
    try { windows = await chrome.windows.getAll({ populate: false }); } catch (e) { windows = []; }
    if (isStaleFocus(ts, gen)) return;
    hasFocused = (windows || []).some(w => w && w.focused);
  }
  const claimed = await claimFocus(ts);
  if (isStaleFocus(ts, gen)) return;
  if (!claimed) {
    await reportFocus(f, 'extension-claim-failed', '未抢到接管权，可能由另一个浏览器扩展处理');
    return;
  }

  await reportFocus(f, 'extension-switching', hasFocused ? '扩展正在切换已打开的关注页' : '扩展正在跨窗口切换关注页');
  if (isStaleFocus(ts, gen)) return;
  const chosen = chooseWblTab(wblTabs, f.type, windows);
  if (!chosen) {
    await reportFocus(f, 'extension-no-tab', '当前浏览器没有已打开的万宝楼标签');
    return;
  }
  const desired = wantedTab(f.type);
  const keepSamePage = isFollowUrl(chosen.url) && currentFollowTab(chosen.url) === desired &&
    chosen.status === 'complete' && !chosen.discarded;
  const targetUrl = buildFollowUrl(f, desired);
  try {
    // 旧任务在真正 tabs.update 之前必须再检查一次，避免快速连点时覆盖新点击
    if (isStaleFocus(ts, gen)) return;
    if (keepSamePage) {
      await chrome.tabs.update(chosen.id, { active: true });
    } else {
      await chrome.tabs.update(chosen.id, { active: true, url: targetUrl });
    }
    if (isStaleFocus(ts, gen)) return;
    const win = (windows || []).find(w => w && w.id === chosen.windowId);
    await focusWindow(chosen.windowId, !!(win && win.state === 'minimized'));
    if (isStaleFocus(ts, gen)) return;
    await reportFocus(f, 'extension-switched', keepSamePage ? '已切到已打开的关注页标签' : '已切换并打开目标关注页');
  } catch (e) {
    if (!isStaleFocus(ts, gen)) {
      await reportFocus(f, 'extension-error', String((e && e.message) || e));
    }
  }
}

function scheduleFocus(f) {
  const ts = Number(f && f.ts) || 0;
  if (!ts || ts <= lastObservedTs) return;
  if (Date.now() - ts > 25000) { lastObservedTs = ts; return; }
  lastObservedTs = ts;
  focusGeneration += 1;
  const gen = focusGeneration;
  processingTs = ts;
  handleFocus(f, ts, gen)
    .catch(async e => {
      if (gen === focusGeneration && ts === lastObservedTs) {
        await reportFocus(f, 'extension-error', String((e && e.message) || e));
      }
    })
    .finally(function () { if (processingTs === ts) processingTs = 0; });
}

async function pollFocus() {
  if (polling) return;
  polling = true;
  await ensureBridgePortLoaded();
  try {
    const url = bridgeBase() + '/api/focus?client=extension&ver=' + encodeURIComponent(EXT_VERSION) +
      '&browser=' + encodeURIComponent(BROWSER);
    const r = await fetchWithTimeout(url, { cache: 'no-store' }, 2000);
    if (r && r.ok) {
      const d = await r.json();
      if (d && d.focus) scheduleFocus(d.focus);
    }
  } catch (e) {}
  finally { polling = false; }
}

function startPolling() {
  if (pollTimer === null) pollTimer = setInterval(pollFocus, POLL_MS);
  pollFocus();
}

function scheduleWsReconnect() {
  if (wsReconnectTimer !== null) return;
  wsReconnectTimer = setTimeout(function () {
    wsReconnectTimer = null;
    ensureWebSocket();
  }, 3000);
}

async function ensureWebSocket() {
  if (typeof WebSocket === 'undefined') return;
  await ensureBridgePortLoaded();
  if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
  if (wsReconnectTimer !== null) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  // 旧的连接可能处于 CLOSING(2)/CLOSED(3)：先摘掉它的回调再替换，
  // 避免旧连接晚到的 onclose 把新连接引用清空或重复排重连。
  const oldWs = ws;
  if (oldWs) {
    ws = null;
    try {
      oldWs.onopen = null;
      oldWs.onmessage = null;
      oldWs.onerror = null;
      oldWs.onclose = null;
      if (oldWs.readyState === 0 || oldWs.readyState === 1) oldWs.close();
    } catch (e) {}
  }
  let sock;
  try {
    sock = new WebSocket(wsUrl() + '?ver=' + encodeURIComponent(EXT_VERSION) + '&browser=' + encodeURIComponent(BROWSER));
  } catch (e) {
    ws = null;
    startPolling();
    scheduleWsReconnect();
    return;
  }
  ws = sock;
  // 所有回调只认自己这条连接；被替换/关闭的旧连接事件一律忽略
  sock.onopen = function () {
    if (ws !== sock) return;
    startPolling(); pollFocus();
  };
  sock.onmessage = function () {
    if (ws !== sock) return;
    startPolling(); pollFocus();
  };
  sock.onerror = function () {
    if (ws !== sock) return;
    try { sock.close(); } catch (e) {}
  };
  sock.onclose = function () {
    if (ws !== sock) return;
    ws = null;
    startPolling();
    scheduleWsReconnect();
  };
}

function ensureAlarm() {
  try {
    if (!chrome.alarms) return;
    chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
  } catch (e) {}
}

function loadBridgePort() {
  return new Promise(function (resolve) {
    try {
      if (!chrome.storage || !chrome.storage.local) { resolve(bridgePort); return; }
      chrome.storage.local.get('wblPort', function (data) {
        const p = normalizePort(data && data.wblPort);
        if (p) bridgePort = p;
        resolve(bridgePort);
      });
    } catch (e) { resolve(bridgePort); }
  });
}

function ensureBridgePortLoaded() {
  if (!portReady) portReady = loadBridgePort().catch(function () { return bridgePort; });
  return portReady;
}

function reconnectBridge() {
  if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; }
  if (wsReconnectTimer !== null) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
  const oldWs = ws;
  ws = null;
  if (oldWs) {
    try { oldWs.onclose = null; oldWs.onerror = null; oldWs.close(); } catch (e) {}
  }
  polling = false;
  startPolling();
  ensureWebSocket();
}

function onStorageChanged(changes, area) {
  if (area !== 'local' || !changes || !changes.wblPort) return;
  const p = normalizePort(changes.wblPort.newValue) || DEFAULT_PORT;
  if (p === bridgePort) return;
  bridgePort = p;
  reconnectBridge();
}

async function boot() {
  await ensureBridgePortLoaded();
  ensureAlarm();
  startPolling();
  ensureWebSocket();
}

try {
  if (chrome.runtime && chrome.runtime.onInstalled) chrome.runtime.onInstalled.addListener(boot);
  if (chrome.runtime && chrome.runtime.onStartup) chrome.runtime.onStartup.addListener(boot);
} catch (e) {}
try {
  if (chrome.alarms && chrome.alarms.onAlarm) {
    chrome.alarms.onAlarm.addListener(function (alarm) {
      if (alarm && alarm.name === KEEPALIVE_ALARM) boot();
    });
  }
} catch (e) {}
try {
  if (chrome.action && chrome.action.onClicked) {
    chrome.action.onClicked.addListener(async function () {
      try {
        const tabs = await queryWblTabs();
        let windows = [];
        try { windows = await chrome.windows.getAll({ populate: false }); } catch (e) {}
        const followTabs = tabs.filter(t => isFollowUrl(t.url));
        const chosen = chooseWblTab(followTabs.length ? followTabs : tabs, 3, windows);
        if (chosen) {
          const targetUrl = isFollowUrl(chosen.url)
            ? null
            : buildFollowUrl({ type: 3 }, 'skin');
          await chrome.tabs.update(chosen.id, targetUrl ? { active: true, url: targetUrl } : { active: true });
          const win = (windows || []).find(w => w && w.id === chosen.windowId);
          await focusWindow(chosen.windowId, !!(win && win.state === 'minimized'));
        } else {
          await chrome.tabs.create({ url: 'https://jx3.seasunwbl.com/follow?t=skin', active: true });
        }
      } catch (e) {}
    });
  }
} catch (e) {}

try {
  if (chrome.storage && chrome.storage.onChanged) chrome.storage.onChanged.addListener(onStorageChanged);
} catch (e) {}
if (typeof globalThis !== 'undefined' && globalThis.__WBL_EXT_TEST__) {
  globalThis.__wblExtTest = {
    handleFocus: handleFocus,
    scheduleFocus: scheduleFocus,
    chooseWblTab: chooseWblTab,
    buildFollowUrl: buildFollowUrl,
    queryWblTabs: queryWblTabs,
    pollFocus: pollFocus,
    reportFocus: reportFocus,
    claimFocus: claimFocus,
    getBridgePort: function () { return bridgePort; },
    setBridgePort: function (p) { bridgePort = normalizePort(p) || DEFAULT_PORT; return bridgePort; },
    getBridgeBase: bridgeBase,
    getState: function () { return { lastObservedTs: lastObservedTs, processingTs: processingTs, focusGeneration: focusGeneration }; },
    resetState: function () { lastObservedTs = 0; processingTs = 0; focusGeneration = 0; polling = false; },
  };
} else {
  boot();
}
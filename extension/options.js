'use strict';

const DEFAULT_PORT = 17873;

function normalizePort(v) {
  const n = Number(String(v || '').trim());
  return Number.isInteger(n) && n >= 1024 && n <= 65535 ? n : 0;
}

function setStatus(text, cls) {
  const el = document.getElementById('status');
  el.textContent = text || '';
  el.className = cls || '';
}

function loadPort() {
  return new Promise(function (resolve) {
    try {
      if (!chrome.storage || !chrome.storage.local) { resolve(DEFAULT_PORT); return; }
      chrome.storage.local.get('wblPort', function (data) {
        resolve(normalizePort(data && data.wblPort) || DEFAULT_PORT);
      });
    } catch (e) { resolve(DEFAULT_PORT); }
  });
}

document.addEventListener('DOMContentLoaded', async function () {
  const input = document.getElementById('port');
  const saveBtn = document.getElementById('save');
  const testBtn = document.getElementById('test');
  input.value = String(await loadPort());

  saveBtn.addEventListener('click', async function () {
    const p = normalizePort(input.value);
    if (!p) {
      setStatus('端口需为 1024～65535 之间的整数。', 'err');
      return;
    }
    try {
      await chrome.storage.local.set({ wblPort: p });
      input.value = String(p);
      setStatus('已保存端口 ' + p + '，扩展将自动重连。油猴脚本也请从新端口地址重新安装/更新。', 'ok');
    } catch (e) {
      setStatus('保存失败：' + String((e && e.message) || e), 'err');
    }
  });

  testBtn.addEventListener('click', async function () {
    const p = normalizePort(input.value);
    if (!p) {
      setStatus('端口需为 1024～65535 之间的整数。', 'err');
      return;
    }
    setStatus('正在测试端口 ' + p + '…', '');
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 2500);
    try {
      const r = await fetch('http://127.0.0.1:' + p + '/api/ping', { cache: 'no-store', signal: ctrl.signal });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d && d.ok) setStatus('连接成功：端口 ' + p + ' 上的桌面小组件正在运行。', 'ok');
      else setStatus('端口 ' + p + ' 返回异常（HTTP ' + r.status + '）。', 'err');
    } catch (e) {
      setStatus('连接失败：请确认桌面小组件已启动，且 config.json 的 port 与 ' + p + ' 一致。', 'err');
    } finally {
      clearTimeout(timer);
    }
  });
});
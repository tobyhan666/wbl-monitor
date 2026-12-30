// 告诉同浏览器的油猴脚本：本页面所在浏览器已安装切换助手，标签切换交给扩展处理，避免两边同时跳转
(function () {
  'use strict';
  function mark() {
    try {
      if (document.documentElement) {
        document.documentElement.setAttribute('data-wbl-ext-v1', '1');
        return true;
      }
    } catch (e) {}
    return false;
  }
  if (mark()) return;
  // 极少数 document-start 时机下根节点尚未创建：等它出现后立刻补上标记
  try {
    if (typeof MutationObserver !== 'undefined') {
      const mo = new MutationObserver(function () {
        if (mark()) { try { mo.disconnect(); } catch (e) {} }
      });
      mo.observe(document, { childList: true, subtree: true });
    }
  } catch (e) {}
  document.addEventListener('readystatechange', mark, { once: true });
})();
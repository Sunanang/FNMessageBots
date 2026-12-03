/* 外观偏好：服务端持久化优先；浏览器缓存跟显示结果对齐，避免页面与巡检配图分叉。 */
(() => {
  "use strict";
  const root = document.documentElement;
  const key = "fnmb_theme";
  const valid = value => value === "dark" || value === "light";
  let localMode;
  try { localMode = localStorage.getItem(key); } catch (_) { /* 部分 NAS WebView 禁止本地存储 */ }
  const saved = root.getAttribute("data-saved-theme");
  // 有服务端记录就用服务端；否则用本地；都没有才浅色。
  let mode = valid(saved) ? saved : valid(localMode) ? localMode : "light";
  let committed = mode;
  let revision = 0;
  let pending = Promise.resolve();

  function cache(value) {
    try { localStorage.setItem(key, value); } catch (_) { /* 服务端仍保存偏好 */ }
  }

  function apply(value) {
    mode = value;
    root.setAttribute("data-theme", mode);
    const button = document.getElementById("theme-toggle-btn");
    if (button) {
      button.textContent = mode === "dark" ? "☀" : "🌙";
      button.title = mode === "dark" ? "切换到浅色模式" : "切换到深色模式";
      button.setAttribute("aria-label", button.title);
    }
  }

  function persist(theme, {revertOnFail = false, announceError = true} = {}) {
    const ownRevision = ++revision;
    pending = pending.then(async () => {
      const response = await fetch("api/ui-preferences", {
        method: "POST", credentials: "include", keepalive: true,
        headers: {"Content-Type": "application/json"}, body: JSON.stringify({theme}),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok || !body.ok) {
        const err = new Error(body.message || "主题保存失败");
        err.status = response.status;
        throw err;
      }
      committed = theme;
      cache(theme);
    }).catch(error => {
      if (revertOnFail && revision === ownRevision) apply(committed);
      // 未登录 401 等愈合写入失败不打扰状态栏；手动切换失败才提示。
      if (announceError && error && error.status !== 401) {
        window.dispatchEvent(new CustomEvent("fnmb-theme-error", {detail: error.message || "主题保存失败"}));
      }
    });
    return pending;
  }

  function toggle() {
    const next = mode === "dark" ? "light" : "dark";
    apply(next);
    persist(next, {revertOnFail: true, announceError: true});
  }

  // 重装后服务端没偏好、浏览器还记着旧主题：页面已按本地显示，补写服务端，配图才能一致。
  let healQueued = false;
  function syncLocalToServerIfNeeded() {
    if (healQueued || valid(saved) || !valid(localMode) || localMode !== mode) return;
    healQueued = true;
    persist(mode, {revertOnFail: false, announceError: false});
  }

  window.fnmbTheme = {
    bindToggle() {
      const button = document.getElementById("theme-toggle-btn");
      apply(mode);
      cache(mode); // 显示结果写回本地，避免服务端/本地继续分叉
      if (button && !button.dataset.themeBound) {
        button.dataset.themeBound = "true";
        button.addEventListener("click", toggle);
      }
      syncLocalToServerIfNeeded();
    },
  };

  apply(mode);
  cache(mode);
  // 子页没有切换按钮也会加载本脚本；服务端缺失时同样补写，保证配图主题一致。
  syncLocalToServerIfNeeded();
})();

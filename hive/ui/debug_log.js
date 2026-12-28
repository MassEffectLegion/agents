/* debug_log.js — 0.8.2 (r218, key_gemma): debug-логирование UI hive.
   Логирует: каждый КЛИК (element#id), каждое изменение select/input (debounce),
   каждый вызов pywebview.api.* (через Proxy-обёртку, кроме poll-методов),
   необработанные ошибки (window.onerror + unhandledrejection).
   Всё уходит в Python api.debug_log() -> hive.log (level DEBUG/ERROR).
   Отключение: HIVE_DEBUG=0 (env). SafeLog сам скрывает токен. */
(function () {
  "use strict";
  if (window.__beeDebugLog) return;
  window.__beeDebugLog = true;

  var POLL = { chat_poll: 1, agent_poll: 1, checker_poll: 1 };
  var q = [];            // очередь строк
  var flushing = false;
  var ready = false;

  function ts() {
    var d = new Date();
    function p(n, l) { var s = String(n); while (s.length < (l || 2)) s = "0" + s; return s; }
    return p(d.getFullYear(), 4) + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      " " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds()) +
      "." + p(d.getMilliseconds(), 3);
  }

  function describe(el) {
    try {
      var tag = (el.tagName || "?").toLowerCase();
      var id = el.id ? "#" + el.id : "";
      var cls = (el.className && typeof el.className === "string")
        ? "." + el.className.trim().split(/\s+/).slice(0, 2).join(".")
        : "";
      var txt = (el.tagName === "BUTTON" || el.tagName === "LABEL") && el.textContent
        ? ' "' + el.textContent.trim().slice(0, 40) + '"' : "";
      return tag + id + cls + txt;
    } catch (e) { return "?"; }
  }

  function log(level, msg) {
    var line = ts() + " [" + level + "] [ui] " + msg;
    if (window.console && console.log) try { console.log(line); } catch (e) {}
    q.push(line);
    if (q.length > 200) q = q.slice(-200);
    flush();
  }

  function flush() {
    if (!ready || flushing || q.length === 0) return;
    var api = (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
    if (!api || typeof api.debug_log !== "function") return;
    var batch = q.splice(0, q.length);
    flushing = true;
    try {
      var pr = api.debug_log(batch.join("\n"));
      Promise.resolve(pr).catch(function () {}).then(function () { flushing = false; });
    } catch (e) { flushing = false; }
  }

  // ---- 1) клики ----
  document.addEventListener("click", function (ev) {
    var el = ev.target;
    if (!el || !el.tagName) return;
    if (el.tagName === "HTML" || el.tagName === "BODY") return;
    log("DEBUG", "click: " + describe(el));
  }, true);

  // ---- 2) изменения select/input/textarea (важно: выбор модели) ----
  var debTimer = null, debBuf = [];
  document.addEventListener("change", function (ev) {
    var el = ev.target;
    if (!el || !el.tagName) return;
    var extra = "";
    if (el.tagName === "SELECT") extra = " -> value=" + String(el.value).slice(0, 60);
    if (el.type === "checkbox") extra = " -> " + (el.checked ? "checked" : "unchecked");
    log("DEBUG", "change: " + describe(el) + extra);
  }, true);
  document.addEventListener("input", function (ev) {
    var el = ev.target;
    if (!el || !el.tagName) return;
    debBuf.push(describe(el) + " -> " + String(el.value || "").slice(0, 40));
    if (debTimer) clearTimeout(debTimer);
    debTimer = setTimeout(function () {
      log("DEBUG", "input(" + debBuf.length + "): " + debBuf.slice(-5).join(" | "));
      debBuf = [];
    }, 700);
  }, true);

  // ---- 3) обёртка pywebview.api (все вызовы JS->Python) ----
  function wrapApi(api) {
    if (api.__beeWrapped) return api;
    try {
      var wrapped = {};
      for (var name in api) {
        if (typeof api[name] !== "function") { wrapped[name] = api[name]; continue; }
        (function (name, fn) {
          wrapped[name] = function () {
            var args = Array.prototype.slice.call(arguments);
            var brief;
            try {
              brief = JSON.stringify(args).slice(0, 200);
            } catch (e) { brief = "[unserializable args]"; }
            var t0 = Date.now();
            var p;
            try { p = fn.apply(api, args); } catch (e) {
              log("ERROR", "api " + name + "(" + brief + ") EXC(sync): " + String(e && e.message || e).slice(0, 200));
              throw e;
            }
            return Promise.resolve(p).then(
              function (res) {
                if (!POLL[name]) log("DEBUG", "api " + name + "(" + brief + ") ok " + (Date.now() - t0) + "ms -> " + JSON.stringify(res).slice(0, 160));
                return res;
              },
              function (err) {
                log("ERROR", "api " + name + "(" + brief + ") REJ " + (Date.now() - t0) + "ms: " + String((err && err.message) || err).slice(0, 250));
                throw err;
              });
          };
        })(name, api[name]);
      }
      wrapped.__beeWrapped = true;
      return wrapped;
    } catch (e) { return api; }
  }

  // pywebview.api появляется динамически — ловим момент установки
  try {
    Object.defineProperty(window.pywebview, "api", {
      configurable: true,
      get: function () { return wrappedApi || null; },
      set: function (v) { wrappedApi = wrapApi(v); ready = true; flush(); }
    });
  } catch (e) { /* старый webview без defineProperty — fall back ниже */ }
  var wrappedApi = null;

  // ---- 4) необработанные ошибки ----
  window.addEventListener("error", function (ev) {
    log("ERROR", "window.onerror: " + String(ev.message).slice(0, 200) +
      " @ " + String(ev.filename || "").split("/").pop() + ":" + ev.lineno + ":" + ev.colno);
  });
  window.addEventListener("unhandledrejection", function (ev) {
    var r = ev.reason;
    log("ERROR", "unhandledrejection: " + String((r && r.message) || r).slice(0, 250));
  });

  log("DEBUG", "debug_log.js активен (0.8.2 r218)");
})();

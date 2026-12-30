/* health.js — 0.9.15 (ревью qwen4-max: громкая диагностика вместо «тихих деградаций»).
   Показывает баннер, ЕСЛИ UI не инициализировался: agent.js не запустился
   (SyntaxError/недоступен) ИЛИ мост pywebview не готов. Прямой ответ на жалобу
   «кнопки не нажимаются, в логах ошибок нет» — теперь причина видна в окне. */
(function () {
  "use strict";
  if (window.__hiveHealth) return;
  window.__hiveHealth = true;
  function show(text, level) {
    var b = document.getElementById("ui-health-banner");
    if (!b) {
      b = document.createElement("div");
      b.id = "ui-health-banner";
      b.className = "hidden";
      document.body.insertBefore(b, document.body.firstChild);
    }
    b.className = "ui-health-banner ui-health-" + level;
    b.innerHTML = text;
  }
  function hide() {
    var b = document.getElementById("ui-health-banner");
    if (b) b.className = "hidden";
  }
  function dlog(level, msg) {
    try {
      var api = window.pywebview && window.pywebview.api;
      if (api && typeof api.debug_log === "function") {
        api.debug_log("[" + level + "] [health] " + msg);
      }
    } catch (e) {}
  }
  function check() {
    var pyw = (window.pywebview && window.pywebview.api) ? true : false;
    var agentInit = (window.__hiveAgentInit === true);
    if (!pyw && !agentInit) {
      show('<b>⚠ hive: интерфейс не инициализирован</b><br>' +
           'мост pywebview не готов и agent.js не запустился. Возможна ошибка ' +
           'загрузки/парсинга agent.js. Перезапустите приложение; если повторится — ' +
           'сообщите версию (в hive.log: строки [health]/[ui]).', "err");
      dlog("ERROR", "UI not initialized after delay (pywebview=" + pyw + ", agentInit=" + agentInit + ")");
      return;
    }
    if (pyw && !agentInit) {
      show('<b>⚠ hive: agent.js не инициализировался</b><br>' +
           'кнопки вкладок/задач могут не работать (ошибка парсинга agent.js). ' +
           'Перезапустите; если повторится — сообщите версию (см. hive.log [health]).', "warn");
      dlog("ERROR", "agent.js init missing (pywebview ready but __hiveAgentInit absent)");
      return;
    }
    hide();
  }
  window.addEventListener("pywebviewready", function () { setTimeout(check, 1200); });
  setTimeout(function () { if (!window.__hiveAgentInit) check(); }, 4000);
})();

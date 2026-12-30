/* agent.js — вкладка «Агент» (S4, f4469eda). Опрос событий 250 мс. */
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  const api = () => window.pywebview.api;

  const st = { workdirs: [], dirty: false, settingsCfgPath: '', running: false, timer: null, t0: 0, toolRows: {},
               confirms: {}, humans: {}, tkAnsDrafts: {} };  // v0.3.4: confirms; v0.3.7: humans (hid -> {row, iv, deadline}); 0.9.19 FIX-1: tkAnsDrafts (черновики ответов)

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function shortJson(o, n) {
    let s = "";
    try { s = JSON.stringify(o); } catch (e) { s = String(o); }
    return s.length > n ? s.slice(0, n) + "…" : s;
  }

  /* ---------------- вкладки ---------------- */
  function initTabs() {
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const name = btn.dataset.tab;
        // 0.9.1 (HR 2deffcc6): вкладок 5 — чат/настройки/задачи + БЕКЛОГ и АРХИВ отдельно
        ["tab-chat", "tab-settings", "tab-tasks", "tab-backlog", "tab-archive", "tab-skills", "tab-mcp"].forEach((id) => {
          const p = $(id);
          if (p) p.classList.toggle("hidden", id !== "tab-" + name);
        });
        if (name === "settings") { loadSettingsView(); loadRagCard(); loadModeBlock(); }
        if (name === "skills") { loadSkillsTab(); }   // 0.9.17 P6-UI: вкладка «Навыки»
        if (name === "mcp") { loadMcpTab(); }   // 0.9.18 P-MCP: вкладка «MCP»
        if (name === "tasks" || name === "backlog" || name === "archive") {
          loadTasksView(); startTasksPolling();
          loadTaskSkills();   // 0.9.17 P8: свежий список навыков
        }
      });
    });
  }

  /* ---------------- настройки ---------------- */
  async function loadAgentSettings() {
    let s;
    try { s = await api().agent_settings(); } catch (e) { return; }
    if (!s) return;
    st.modelSel = s.model || "";
    renderModelSelect();
    // 0.8.1 (R1): поля удалённой вкладки — только под if()
    if ($("agent-max-steps")) $("agent-max-steps").value = s.max_steps || 20;
    if ($("agent-max-tokens")) $("agent-max-tokens").value = s.max_tokens || 500000;
    if ($("agent-max-context")) $("agent-max-context").value = s.max_context_tokens || 450000;
    $("agent-rag").checked = !!s.rag_enabled;
    $("agent-rag-topk").value = s.rag_top_k || 5;
    $("agent-rerank").checked = !!s.rerank;
    st.workdirs = (s.workdirs || []).slice();
    renderWorkdirs();
    st.toolsAllowed = (s.tools_allowed || []).slice();
    st.settingsCfgPath = s.config_path || '';
    loadModeBlock();   // 0.6.1 (R1): заполнить блок режима
    const sh0 = $("agent-settings-hint");
    if (sh0 && !sh0.textContent && st.settingsCfgPath) {
      sh0.textContent = 'настройки: ' + st.settingsCfgPath;
      sh0.style.color = '';
    }
    loadTools();
    loadPolicyPanel();
    refreshModels();
    renderAppVersion();   // 0.9.18: метка версии из APP_VERSION (молча, если нет)
    if (!s.have_agent) {
      const h0 = $("agent-hint");
      if (h0) h0.textContent = "пакет hive_agent не найден: " + (s.import_error || "");
      const s0 = $("agent-start");
      if (s0) s0.disabled = true;
    }
  }

  // 0.9.18 (HTQ a2b42ef8): метка версии. Статик в index.html («v0.9.18») верен
  // всегда; если бэкенд отдаёт app_version() — уточняем по APP_VERSION (один
  // источник истины), при отсутствии метода/ошибке молча оставляем статик.
  function renderAppVersion() {
    const el = $("hive-ver");
    if (!el) return;
    const fn = api().app_version;
    if (!fn) return;
    try {
      fn().then((r) => {
        if (r && r.ok && r.version) el.textContent = "v" + r.version;
      }).catch(() => { /* статик остаётся */ });
    } catch (e) { /* статик остаётся */ }
  }

  function renderWorkdirs() {
    const box = $("agent-workdirs");
    /* 0.9.12 A1 */ if (!box) return;   // id удалён из index.html в 0.8.1 (R1)
    box.innerHTML = "";
    st.workdirs.forEach((p, i) => {
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.innerHTML = esc(p) + ' <b data-i="' + i + '">×</b>';
      chip.querySelector("b").addEventListener("click", () => {
        st.workdirs.splice(i, 1);
        renderWorkdirs();
        markDirty(true);
        agentSettingsSave();   // путь из диалога — сохраняем сразу
      });
      box.appendChild(chip);
    });
    const sw = $("agent-start");
    if (sw) sw.disabled = st.running || st.workdirs.length === 0;
  }

  async function addWorkdir() {
    try {
      const r = await api().agent_pick_workdirs();
      (r.paths || []).forEach((p) => {
        if (st.workdirs.indexOf(p) < 0) st.workdirs.push(p);
      });
      renderWorkdirs();
    } catch (e) { /* отмена диалога */ }
  }

  /* ---------------- модели (v0.3.1, f89fbdcb) ----------------
     v0.3.0 было: <input list> + <datalist>. datalist фильтрует подсказки по уже
     вписанному тексту, а поле предзаполнено моделью из конфига -> в списке
     оставалась ровно одна модель (замечание человека 14.12). Стало: нативный
     <select> со всеми моделями API + ручной ввод через «… другая». */
  const CUSTOM_MODEL = "__custom__";

  function modelKindLabel(id) {
    // типы endpoints в /v1/models: агенту нужны только чат-модели
    const s = String(id || "").toLowerCase();
    if (s.indexOf("embed") >= 0) return "  [embedding \u2014 не для агента]";
    if (s.indexOf("rerank") >= 0) return "  [reranker \u2014 не для агента]";
    if (s.indexOf("whisper") >= 0 || s.indexOf("asr") >= 0) return "  [speech]";
    if (s.indexOf("image") >= 0 || s.indexOf("berta") >= 0) return "  [генерация картинок]";
    return "";
  }

  function mkOpt(v, label) {
    const o = document.createElement("option");
    o.value = v;
    o.textContent = label;
    return o;
  }

  function applyCustomVisibility() {
    const sel = $("agent-model"), cust = $("agent-model-custom");
    if (!sel || !cust) return;
    const isCustom = sel.value === CUSTOM_MODEL;
    cust.classList.toggle("hidden", !isCustom);
    if (isCustom && !cust.value) cust.value = st.modelSel || "";
  }

  function renderModelSelect() {
    const sel = $("agent-model");
    if (!sel) return;
    const cur = st.modelSel || "";
    const ids = (st.models || []).map((m) => (m && typeof m === "object") ? m.id : m);  // 0.8.2 r218
    sel.innerHTML = "";
    if (cur && ids.indexOf(cur) < 0) sel.appendChild(mkOpt(cur, cur + "  (из настроек)"));
    // 0.8.2 r218: tolerate list[str] (старый контракт) - рендерим и объекты, и строки
    (st.models || []).forEach((m0) => {
      const m = (m0 && typeof m0 === "object") ? m0 : { id: String(m0 || ""), vision: false };
      sel.appendChild(mkOpt(m.id, m.id + (m.vision === true ? "  [vision]" : "") +
        modelKindLabel(m.id)));
    });
    sel.appendChild(mkOpt(CUSTOM_MODEL, "\u2026 другая (ввести вручную)"));
    if (cur && ids.indexOf(cur) >= 0) sel.value = cur;
    else if (cur) sel.value = CUSTOM_MODEL;
    else if (ids.length) sel.value = ids[0];
    else sel.value = CUSTOM_MODEL;
    applyCustomVisibility();
  }

  function agentModelValue() {
    const sel = $("agent-model"), cust = $("agent-model-custom");
    if (!sel) return (st.modelSel || "").trim();
    if (sel.value !== CUSTOM_MODEL) return sel.value;
    return ((cust && cust.value) || "").trim();
  }

  async function refreshModels() {
    let r;
    try { r = await api().agent_models(); } catch (e) {
      // 0.8.2 r218: ошибка больше НЕ глотается молча - видно в hint и в логе
      const ah0 = $("agent-hint");
      if (ah0) ah0.textContent = "модели: ошибка вызова: " + String((e && e.message) || e).slice(0, 120);
      return;
    }
    if (!$("agent-model")) return;
    const ah = $("agent-hint");
    if (!r || !r.ok) {
      if (r && r.message && ah) ah.textContent = "модели: " + r.message;
      renderModelSelect();
      return;
    }
    st.models = r.models || [];
    st.modelSel = agentModelValue() || st.modelSel || "";
    renderModelSelect();
    if (ah) {
      ah.textContent = "моделей доступно: " + st.models.length + " (выберите из списка)";
      if (modelKindLabel(agentModelValue())) {
        ah.textContent += " \u2014 внимание: выбранная модель не чатная";
      }
    }
  }

  /* ---------------- инструменты (v0.3.0, f89fbdcb) ---------------- */
  async function loadTools() {
    let r;
    try { r = await api().agent_tools(); } catch (e) { return; }
    const list = $("agent-tools-list");
    if (!list || !r || !r.ok) return;
    st.tools = r.tools || [];
    // если в конфиге allowlist пуст — отмечаем всё (пустой выбор = все)
    const allow = st.toolsAllowed || [];
    list.innerHTML = "";
    st.tools.forEach((t) => {
      const lab = document.createElement("label");
      lab.className = "agent-tool";
      const on = allow.length === 0 ? true : allow.indexOf(t.name) >= 0;
      lab.innerHTML = '<input type="checkbox" value="' + esc(t.name) + '"' +
        (on ? " checked" : "") + '>' +
        '<span title="' + esc(t.description) + '">' + esc(t.name) +
        (t.needs_confirm ? " ⚠" : "") + "</span>";
      list.appendChild(lab);
    });
    const tc = $("agent-tools-count");
    if (tc) tc.textContent = st.tools.length;
  }

  function selectedTools() {
    const tl = $("agent-tools-list");
    if (!tl) return [];
    const boxes = Array.prototype.slice.call(
      tl.querySelectorAll("input[type=checkbox]"));
    if (!boxes.length) return [];
    const on = boxes.filter((b) => b.checked).map((b) => b.value);
    // все отмечены => [] (пустой allowlist = все инструменты, экономия токенов схемы)
    return on.length === boxes.length ? [] : on;
  }

  /* ---------------- лента ---------------- */
  function feed() { return $("agent-feed"); }

  /* v0.3.3 (81679b76): копия полного текста каждого блока, чтобы человек мог
     забрать текст агента целиком, а не то, что помещается в ленту. */
  st.feedLog = [];

  function addBlock(cls, html, fullText) {
    const d = document.createElement("div");
    d.className = "agent-block " + cls;
    d.innerHTML = html;
    const _f = feed(); if (!_f) return d; /* ka_g29_guard */ _f.appendChild(d);
    if (_f) _f.scrollTop = _f.scrollHeight;
    const idx = st.feedLog.push({ cls: cls, text: fullText != null ? fullText : html }) - 1;
    d.setAttribute("data-kg-idx", String(idx));
    if (window.kgCopy) {
      window.kgCopy.enhance(d, {
        kind: cls,
        getText: (el) => st.feedLog[+el.getAttribute("data-kg-idx")].text,
      });
    }
    return d;
  }

  /* Результат инструмента: показываем первых N символов, в буфер/копию отдаём
     полностью (событие agent_loop несёт до 20000 символов). */
  function clip(txt, n) {
    const s = String(txt == null ? "" : txt);
    return s.length > n ? s.slice(0, n) + "\n… (скопировано полностью, всего " + s.length + " симв.)" : s;
  }

  /* ---------------- политика «опасных действий» (v0.3.4, 99446aca) --------- */
  async function loadPolicyPanel() {
    let p;
    try { p = await api().agent_policy_get(); } catch (e) { return; }
    if (!p) return;
    const sel = $("agent-policy");
    if (sel) {
      sel.innerHTML = "";
      (p.policies || []).forEach((k) => {
        const o = document.createElement("option");
        o.value = k;
        o.textContent = (p.policy_labels && p.policy_labels[k]) || k;
        sel.appendChild(o);
      });
      sel.value = p.policy || "ask";
    }
    const t = $("agent-confirm-timeout");
    if (t) t.value = p.timeout_sec != null ? p.timeout_sec : 120;
    const hint = $("agent-policy-hint");
    if (hint) {
      const extra = (p.granted_always && p.granted_always.length)
        ? " \u00b7 всегда разрешены: " + p.granted_always.join(", ") : "";
      // v0.4.1 (9686f513, P2-7): «на сессию» видно отдельно: в config.json этих
      // имён нет, они живут до перезапуска hive — иначе человеку непонятно,
      // почему агент прошёл без вопроса.
      const gs = (p.granted_session && p.granted_session.length)
        ? " · на сессию: " + p.granted_session.join(", ") : "";
      hint.textContent = "в конфиге: " + ((p.policy_labels && p.policy_labels[p.persisted]) || p.persisted) + extra + gs;
    }
  }

  async function savePolicy() {
    const sel = $("agent-policy"), t = $("agent-confirm-timeout");
    const hint = $("agent-policy-hint");
    let r = { ok: false, message: "нет ответа" };
    try {
      r = await api().agent_policy_set(sel ? sel.value : null,
        t ? parseInt(t.value, 10) : null);
    } catch (e) { /* ниже обработается как ошибка */ }
    if (hint) hint.textContent = (r && r.ok)
      ? "сохранено (" + ((r.changed || []).join(", ")) + ") — действует сразу"
      : "не сохранено: " + ((r && r.message) || "нет ответа");
    if (r && r.ok) loadPolicyPanel();
  }

  /* ---------------- явное сохранение настроек (v0.3.5, HR 9ef74cfc) ----------
     Замечание человека: «не хватает кнопки "сохранить" после внесения изменений
     в используемые инструменты или переменные среды, из-за чего возникает
     подозрение, что параметры не сохранились». До v0.3.5 выбор инструментов,
     каталоги и параметры жили только в памяти окна и молча терялись при закрытии. */
  function settingsHint(txt, bad) {
    const el = $("agent-settings-hint");
    if (!el) return;
    el.textContent = txt || "";
    el.style.color = bad ? "#ff5c5c" : "#4caf50";
  }

  function markDirty(on, msg) {
    st.dirty = !!on;
    const d = $("agent-dirty");
    if (d) d.classList.toggle("hidden", !st.dirty);
    if (msg) settingsHint(msg, true);
  }

  function collectAgentSettings() {
    return {
      model: agentModelValue(),
      workdirs: st.workdirs.slice(),
      max_steps: ($("agent-max-steps") && parseInt($("agent-max-steps").value, 10)) || 20,
      max_tokens: ($("agent-max-tokens") && parseInt($("agent-max-tokens").value, 10)) || 500000,
      // v0.4.4 (646a286d): бюджет контекста задачи (harvest-трим старых шагов)
      max_context_tokens: ($("agent-max-context") && parseInt($("agent-max-context").value, 10)) || 450000,
      rag_enabled: $("agent-rag") ? $("agent-rag").checked : true,
      rag_top_k: parseInt($("agent-rag-topk").value, 10) || 5,
      rerank_enabled: $("agent-rerank") ? $("agent-rerank").checked : false,
//0.7.1(HR85a31beb N6): переопределение моделей/сервера RAG (опция;
// пусто = не переопределять: агент берёт модели из store.rag_settings()).
      rag_model: ($("agent-rag-model") && $("agent-rag-model").value.trim()) || "",
      rerank_model: ($("agent-rag-rerank-model") && $("agent-rag-rerank-model").value.trim()) || "",
      rag_api_base: ($("agent-rag-api") && $("agent-rag-api").value.trim()) || "",
      tools_allowed: selectedTools(),
      // 0.6.1 (079a96cf R7): режим + level_opts (модели ролям,
      // воркеры, роль, логика). Модель/каталоги идут аргументами
      // agent_start (сигнатура не менялась).
      level: (val("agent-level-mode") || "basic"),
      level_opts: collectModeOpts(),
      // 0.9.20: мультиагентность — 5 слотов агентов, доп. команда, гейт воркеров
      agents: h0920CollectAgents(),
      extra_team: h0920CollectExtraTeam(),
      workers_enabled: (($("agent-workers-enabled") || {}).value === "1"),
    };
  }

  function hhmmss() {
    const n = new Date();
    const z = (x) => ("0" + x).slice(-2);
    return z(n.getHours()) + ":" + z(n.getMinutes()) + ":" + z(n.getSeconds());
  }

  //0.7.1(HR85a31beb N6): карточка RAG/rerank на вкладке Настройки.
  // Агент сам создаёт векторную таблицу в своей БД; здесь клиент может
  // выбрать модели/сервер самостоятельно (опция). Пустое поле = не переопределять.
  async function loadRagCard() {
    let s;
    try { s = await api().agent_settings(); } catch (e) { return; }
    if (!s) return;
    if ($("agent-rag")) $("agent-rag").checked = !!s.rag_enabled;
    if ($("agent-rag-topk")) $("agent-rag-topk").value = String(s.rag_top_k || 5);
    if ($("agent-rag-model")) $("agent-rag-model").value = s.rag_model || "";
    if ($("agent-rerank")) $("agent-rerank").checked = !!s.rerank;
    if ($("agent-rag-rerank-model")) $("agent-rag-rerank-model").value = s.rerank_model || "";
    if ($("agent-rag-api")) $("agent-rag-api").value = s.rag_api_base || "";
  }
  async function ragSave() {
    const h = $("agent-rag-hint");
    if (h) { h.textContent = "сохранение..."; h.style.color = ""; }
    const ok = await agentSettingsSave(true);
    if (h) {
      h.textContent = ok ? "сохранено в config.json" : "не сохранено — см. подсказку на вкладке Агент";
      h.style.color = ok ? "#4caf50" : "#ff5c5c";
    }
  }

  async function agentSettingsSave(silent) {
    settingsHint("сохранение...");
    let r;
    try { r = await api().agent_settings_save(collectAgentSettings()); }
    catch (e) { settingsHint("не сохранено: ошибка вызова " + e, true); return false; }
    if (!r || !r.ok) {
      settingsHint("не сохранено: " + ((r && r.message) || "нет ответа"), true);
      return false;
    }
    st.toolsAllowed = (r.tools_allowed || []).slice();
    markDirty(false);
    let txt = (r.changed || []).length
      ? "сохранено в " + hhmmss() + ": " + r.changed.join(", ")
      : (r.message || "изменений нет — всё уже сохранено");
    if (r.dropped && r.dropped.length) txt += " \u00b7 отброшено (нет в реестре): " + r.dropped.join(",");
    if (r.applies === "next_run") txt += " \u00b7 агент запущен: применится со следующего запуска";
    if (r.config_path) txt += " \u00b7 " + r.config_path;
    if (!silent) settingsHint(txt);
    return true;
  }

  /* ---------------- карточка подтверждения (v0.3.4, 99446aca) -------------
     Чиним: (1) кнопки выключались после первого клика и карточка «протухала»;
     (2) не было видно, сколько агент ждёт; (3) не было уровней «на сессию»/«всегда». */
  function kgBindConfirm(row, tid) {
    const rec = { row: row, deadline: 0, iv: null, answered: false };
    st.confirms[tid] = rec;
    row.querySelectorAll(".kg-allow").forEach((b) => {
      b.addEventListener("click", () => kgAnswer(tid, true, b.getAttribute("data-d")));
    });
    row.querySelector(".kg-deny").addEventListener("click",
      () => kgAnswer(tid, false, "once"));
  }

  async function kgAnswer(tid, allow, decision) {
    const rec = st.confirms[tid];
    if (!rec) return;
    let r = { ok: true };
    try { r = await api().tool_confirm(tid, allow, decision); } catch (e) { r = { ok: false }; }
    if (r && r.ok === false) {
      const cd = rec.row.querySelector(".kg-cd");
      if (cd) cd.textContent = " (ошибка: " + (r.message || "нет ответа") + ")";
      return;   // кнопки остаются активными — можно повторить
    }
    kgStopTick(rec);
    rec.answered = true;
    delete st.confirms[tid];
    rec.row.querySelectorAll("button").forEach((b) => (b.disabled = true));
    rec.row.classList.add(allow ? "confirmed" : "rejected");
    const cd = rec.row.querySelector(".kg-cd");
    if (cd && allow) {
      cd.textContent = decision === "once" ? " ✓ разрешено"
        : decision === "batch" ? " ✓ разрешено + все вызовы этого шага"
        : decision === "session" ? " ✓ разрешено до перезапуска hive"
        : " ✓ разрешено всегда (записано в config)";
    }
  }

  function kgSetDeadline(tid, timeoutSec) {
    const rec = st.confirms[tid];
    if (!rec) return;
    const cd = rec.row.querySelector(".kg-cd");
    if (!timeoutSec || timeoutSec <= 0) {
      if (cd) cd.textContent = " \u00b7 ждёт вашего ответа";
      return;
    }
    rec.deadline = Date.now() + timeoutSec * 1000;
    if (cd) cd.textContent = " \u00b7 ждёт " + timeoutSec + " с";
    kgStopTick(rec);
    rec.iv = setInterval(() => {
      const left = Math.ceil((rec.deadline - Date.now()) / 1000);
      const el = rec.row.querySelector(".kg-cd");
      if (left <= 0) { kgStopTick(rec); if (el) el.textContent = " \u00b7 срок вышел"; return; }
      if (el) el.textContent = " \u00b7 ждёт " + left + " с";
    }, 500);
  }

  function kgMarkExpired(tid, timeoutSec) {
    const rec = st.confirms[tid];
    if (!rec) return;
    kgStopTick(rec);
    delete st.confirms[tid];
    rec.row.querySelectorAll("button").forEach((b) => (b.disabled = true));
    rec.row.classList.add("expired");
    const cd = rec.row.querySelector(".kg-cd");
    if (cd) cd.textContent = " \u00b7 \u2717 срок ожидания истёк (" + (timeoutSec || 0) +
      " с) — действие не выполнено";
  }

  /* ---------------- карточка await_human (v0.3.7, 4820cd03 Пакет A) ----------
     Агент честно спрашивает значение (2FA-код, подтверждение, произвольный ввод).
     Правила: ответ идемпотентен; TTL считает backend (human_prompt_done гасит карточку);
     значение секрета НЕ попадает в ленту и в копирование (в feedLog — только вопрос). */
  function kgHumanRender(ev) {
    const hid = ev.hid;
    const secret = (ev.kind === "otp" || ev.kind === "secret");
    const isConfirm = (ev.kind === "confirm");
    const label = ({ otp: "код подтверждения", secret: "секретное значение",
                     confirm: "подтверждение", input: "ответ" })[ev.kind] || "ответ";
    const btns = isConfirm
      ? '<button class="kg-h-yes">\u2713 Да</button>' +
        '<button class="kg-h-no">\u2717 Нет</button>'
      : '<button class="kg-h-yes">\u2192 Передать</button>' +
        '<button class="kg-h-no">Отклонить</button>';
    const field = isConfirm ? "" :
      '<input class="kg-h-input" type="' + (secret ? "password" : "text") + '"' +
      ' placeholder="' + esc("введите " + label) + '" autocomplete="off">';
    const row = addBlock("tool human",
      "\u2753 Агенту нужен ваш " + "<b>" + esc(label) + "</b> " +
      "<span class='kg-cd'></span>" + "<div>" + esc(ev.question || "") + "</div>" +
      (ev.hint ? "<div class='kg-h-hint'>" + esc(ev.hint) + "</div>" : "") +
      field + "<div class='kg-h-btns'>" + btns + "</div>",
      "\u2753 " + (ev.question || "") + (ev.hint ? "\n" + ev.hint : ""));
    const rec = { row: row, iv: null, deadline: 0, answered: false,
                  secret: secret, isConfirm: isConfirm };
    st.humans[hid] = rec;
    const input = row.querySelector(".kg-h-input");
    row.querySelector(".kg-h-yes").addEventListener("click", () => {
      kgHumanAnswer(hid, "submit");
    });
    row.querySelector(".kg-h-no").addEventListener("click", () => {
      kgHumanAnswer(hid, "decline");
    });
    if (input) {
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); kgHumanAnswer(hid, "submit"); }
      });
      input.focus();
    }
    kgHumanDeadline(hid, ev.timeout_sec);
    return row;
  }

  async function kgHumanAnswer(hid, action) {
    const rec = st.humans[hid];
    if (!rec || rec.answered) return;      // идемпотентность на стороне UI
    const input = rec.row.querySelector(".kg-h-input");
    const value = (action === "submit" && input) ? input.value : "";
    if (action === "submit" && rec.secret && !value.trim()) {
      kgHumanNote(rec, " значение не может быть пустым");
      if (input) input.focus();
      return;                               // кнопки активны — можно ввести
    }
    let r = { ok: true };
    try { r = await api().human_answer(hid, value, action); } catch (e) { r = { ok: false }; }
    if (r && r.ok === false) {
      kgHumanNote(rec, " ошибка: " + (r.message || "нет ответа"));
      return;                               // например, backend отверг пустой OTP
    }
    if (input) { input.value = ""; input.disabled = true; }   // значение НЕ храним в DOM
    kgStopTick(rec);
    rec.answered = true;
    delete st.humans[hid];
    rec.row.querySelectorAll("button").forEach((b) => (b.disabled = true));
    rec.row.classList.add(action === "submit" ? "answered" : "declined");
    const cd = rec.row.querySelector(".kg-cd");
    if (cd) cd.textContent = action === "submit" ? " \u2713 передано" : " \u2717 отклонено";
  }

  function kgHumanNote(rec, txt) {
    const cd = rec.row.querySelector(".kg-cd");
    if (cd) cd.textContent = txt;
  }

  function kgHumanDeadline(hid, timeoutSec) {
    const rec = st.humans[hid];
    if (!rec) return;
    const cd = rec.row.querySelector(".kg-cd");
    if (!timeoutSec || timeoutSec <= 0) {
      if (cd) cd.textContent = " \u00b7 жду вашего ответа";
      return;
    }
    rec.deadline = Date.now() + timeoutSec * 1000;
    if (cd) cd.textContent = " \u00b7 жду " + timeoutSec + " с";
    kgStopTick(rec);
    rec.iv = setInterval(() => {
      const left = Math.ceil((rec.deadline - Date.now()) / 1000);
      const el = rec.row.querySelector(".kg-cd");
      if (!el) { kgStopTick(rec); return; }
      if (left <= 0) { kgStopTick(rec); el.textContent = " \u00b7 срок вышел"; return; }
      el.textContent = " \u00b7 жду " + left + " с";
    }, 500);
  }

  function kgHumanClose(hid, state) {
    const rec = st.humans[hid];
    if (!rec) return;                        // уже отвечены locally — не трогаем
    kgStopTick(rec);
    rec.answered = true;
    delete st.humans[hid];
    const input = rec.row.querySelector(".kg-h-input");
    if (input) { input.value = ""; input.disabled = true; }
    rec.row.querySelectorAll("button").forEach((b) => (b.disabled = true));
    rec.row.classList.add(state === "answered" ? "answered" : "expired");
    const cd = rec.row.querySelector(".kg-cd");
    if (cd && state !== "answered") {
      cd.textContent = " \u2717 срок ожидания истёк — агент продолжил без ответа";
    }
  }

  function kgStopTick(rec) {
    if (rec && rec.iv) { clearInterval(rec.iv); rec.iv = null; }
  }

  // 0.9.3 (47aa6c4c, A2 п.9): маскирование секретов в approve-блоке MCP
  // (ключи token/secret/password/api_key/authorization/cookie -> "***").
  function kgMaskSecrets(obj) {
    const RX = /(token|secret|password|passwd|api[_-]?key|authorization|cookie)/i;
    function walk(v, depth) {
      if (v === null || typeof v !== "object" || depth > 6) return v;
      if (Array.isArray(v)) return v.map((x) => walk(x, depth + 1));
      const out = {};
      Object.keys(v).forEach((k) => {
        out[k] = RX.test(k) ? "***" : walk(v[k], depth + 1);
      });
      return out;
    }
    return walk(obj, 0);
  }

  function renderEvent(ev) {
    const t = ev.type;
    if (t === "thinking") {
      addBlock("thinking", esc(ev.text || ""), ev.text || "");
    } else if (t === "reasoning") {
      const rt = ev.text || ev.content || "";
      addBlock("reasoning", "▸ " + esc(rt), rt);
    } else if (t === "tool_call_start") {
      const row = addBlock("tool", "🔧 <b>" + esc(ev.name) + "</b> " +
        "<span class='args'>" + esc(shortJson(ev.args, 160)) + "</span> " +
        "<span class='res'>…</span>",
        "🔧 " + ev.name + "\nАРУГМЕНТЫ:\n" +
        JSON.stringify(ev.args, null, 2));
      st.toolRows[ev.tool_call_id] = row;
    } else if (t === "tool_confirm_required") {
      // v0.3.4 (99446aca): карточка живёт до ответа/истечения TTL; 4 уровня решения;
      // кнопки НЕ выключаются навсегда после клика (раньше «кнопка протухала»).
      // 0.9.3 (47aa6c4c, A2 п.9 / A4): MCP-вызов — ВСЕГДА ручной approve,
      // decision=once; «на сессию»/«всегда»/«пакет» для mcp:* НЕ показываем.
      const tid = ev.tool_call_id;
      const meta = ev.meta || {};
      const cands = meta.batch_candidates || [];
      const nBatch = cands.length - 1;
      const isMcp = String(ev.name || "").indexOf("mcp:") === 0;
      const mcpSrv = ev.server || (isMcp && String(ev.name).indexOf("/") > 0
        ? String(ev.name).slice(4).split("/")[0] : "");
      const mcpTool = ev.tool || (isMcp && String(ev.name).indexOf("/") > 0
        ? String(ev.name).slice(4).split("/").slice(1).join("/") : "");
      const mcpArgs = isMcp ? kgMaskSecrets(ev.args) : ev.args;
      const batchBtn = (nBatch > 0 && !isMcp)
        ? "<button class='btn-secondary kg-allow' data-d='batch' " +
          "title='Разрешит все write-вызовы этого шага; на следующем шаге вопрос вернётся'>" +
          "⚡ Разрешить все в этом шаге (+" + nBatch + ")</button> "
        : "";
      const mcpHead = isMcp
        ? "\u26a0 <b>MCP-сервер: " + esc(mcpSrv) + "</b> ·инструмент <b>" +
          esc(mcpTool) + "</b> требует подтверждения "
        : "\u26a0 <b>" + esc(ev.name) + "</b> требует подтверждения ";
      const mcpBtns = isMcp
        ? "<button class='btn-primary kg-allow' data-d='once'>Подтвердить</button> " +
          "<button class='btn-danger kg-deny'>Отклонить</button>"
        : "<button class='btn-primary kg-allow' data-d='once'>Разрешить</button> " + batchBtn +
          "<button class='btn-secondary kg-allow' data-d='session'>Разрешить на сессию</button> " +
          "<button class='btn-secondary kg-allow' data-d='always'>Разрешить всегда</button> " +
          "<button class='btn-danger kg-deny'>Отклонить</button>";
      const row = addBlock("tool confirm",
        mcpHead +
        "<span class='kg-cd'></span>" +
        (isMcp ? "<div class='kg-mcp-name'>" + esc(ev.name) + "</div>" : "") +
        "<pre>" + esc(shortJson(mcpArgs, 600)) + "</pre>" +
        "<div class='kg-cd-btns'>" + mcpBtns + "</div>",
        "\u26a0 " + ev.name + " требует подтверждения\n" + JSON.stringify(mcpArgs, null, 2));
      kgBindConfirm(row, tid);
      row.querySelector(".kg-deny").focus();
    } else if (t === "mcp_server_status") {
      // 0.9.3 (47aa6c4c, A2 п.9): статус MCP-сервера
      const stMap = { disabled: "выключен", starting: "запуск…",
        initializing: "инициализация…", ready: "готов", restarting: "перезапуск",
        stopping: "остановка", stopped: "остановлен", failed: "ошибка" };
      addBlock("mcp status",
        "MCP <b>" + esc(ev.server || ev.name || "") + "</b>: " +
        esc(stMap[ev.status] || ev.status || "") +
        (ev.tools != null ? " · инструментов: " + ev.tools : "") +
        (ev.hidden ? " (скрыто " + ev.hidden + ")" : "") +
        (ev.error ? " <span class='hint'>" + esc(ev.error) + "</span>" : ""),
        "MCP " + (ev.server || ev.name || "") + ": " + (ev.status || "") +
        (ev.error ? " — " + ev.error : ""));
    } else if (t === "mcp_tools_changed") {
      addBlock("mcp status",
        "MCP <b>" + esc(ev.server || "") + "</b>: список инструментов изменился (" +
        (ev.count || 0) + ")",
        "MCP " + (ev.server || "") + ": tools_changed, count=" + (ev.count || 0));
    } else if (t === "mcp_tool_filtered") {
      addBlock("mcp status",
        "MCP <b>" + esc(ev.server || "") + "</b>: инструмент <b>" +
        esc(ev.tool || "") + "</b> скрыт",
        "MCP " + (ev.server || "") + ": " + (ev.tool || "") + " filtered");
    } else if (t === "human_prompt_required") {
      kgHumanRender(ev);                      // v0.3.7: карточка await_human
    } else if (t === "human_prompt_done") {
      kgHumanClose(ev.hid, ev.state);         // backend закрыл (TTL/stop/ответ из другого места)
    } else if (t === "auto_approved") {
      // v0.4.1 (P2-7): действие прошло без вопроса — обязательно говорим почему.
      // Молчаливое автонажатие выглядит для человека как «агент делает что хочет».
      const lvl = { profile: "⚑ всегда разрешён (config)",
                    session: "⚑ разрешён на сессию",
                    policy: "⚑ политика «разрешить всегда»",
                    batch: "⚡ пакет этого шага",
                    denied: "⛔ отклонён политикой, без вопроса" }[ev.level] || ev.level;
      addBlock("auto approve",
        "<b>" + esc(ev.name) + "</b> → " + esc(lvl) +
        " <span class='hint'>" + esc(ev.reason || "") + "</span>",
        "⚑ " + ev.name + ": " + (ev.reason || ev.level));
    } else if (t === "confirm_batch_activated") {
      addBlock("auto approve",
        "⚡ пакет шага: без вопросов пройдут " + (ev.count || 0) + " — " +
        esc((ev.tools || []).join(", ")),
        "⚡ пакет шага: " + (ev.tools || []).join(", "));
    } else if (t === "tool_confirm_timer") {
      kgSetDeadline(ev.tool_call_id, ev.timeout_sec);
    } else if (t === "tool_confirm_expired") {
      kgMarkExpired(ev.tool_call_id, ev.timeout_sec);
    } else if (t === "tool_call_result") {
      const row = st.toolRows[ev.tool_call_id];
      const ok = ev.ok;
      const full = String(ev.result == null ? "" : ev.result);
      const txt = (ok ? "✓ " : "✗ ") + esc(clip(full, 400)).replace(/\n/g, "<br>") +
        " <i>(" + (ev.latency_ms || 0) + "мс)</i>";
      if (row) {
        row.classList.add(ok ? "ok" : "err");
        row.querySelector(".res").innerHTML = txt;
        // в копию — весь результат инструмента, а не витрина в 400 символов
        const i = +row.getAttribute("data-kg-idx");
        st.feedLog[i].text = "🔧 " + ev.name + " " + (ok ? "✓" : "✗") +
          " (" + (ev.latency_ms || 0) + "мс)\nРЕЗУЛЬТАТ:\n" + full;
      } else {
        addBlock("tool " + (ok ? "ok" : "err"), "🔧 <b>" + esc(ev.name) + "</b> " + txt,
          "🔧 " + ev.name + "\nРЕЗУЛЬТАТ:\n" + full);
      }
    } else if (t === "assistant_message") {
      const at = ev.text || ev.content || "";
      addBlock("assistant", esc(at), at);
    } else if (t === "usage") {
      updateStatus(ev);
    } else if (t === "done") {
      const dt2 = ev.text || ev.final_text || "";
      addBlock("done", "✓ готово" + (dt2 ? ": " + esc(dt2) : ""), dt2);
    } else if (t === "stopped") {
      addBlock("stopped", "■ остановлено");
    } else if (t === "error") {
      const em = ev.message || "ошибка";
      addBlock("error", "✗ " + esc(em), em);
    }
  }

  function updateStatus(u) {
    const parts = [];
    if (u.tok_s != null) parts.push("tok/s " + u.tok_s);
    if (u.prompt != null) parts.push("prompt " + u.prompt + " / compl " + u.completion +
      " / total " + u.total);
    if (u.cached) parts.push("cached " + u.cached);
    if (u.steps != null) parts.push("шаг " + u.steps);
    if (parts.length) $("agent-status").textContent = parts.join(" | ");
  }

  /* ---------------- запуск/опрос ---------------- */
  function setRunning(on) {
    st.running = on;
    $("agent-start").disabled = on || st.workdirs.length === 0;
    $("agent-stop").disabled = !on;
    $("agent-task").disabled = on;
  }

  async function startAgent() {
    const task = $("agent-task").value.trim();
    if (!task) { $("agent-task").focus(); return; }
    if (!agentModelValue()) {
      $("agent-hint").textContent = "Укажите модель (список или поле ручного ввода)";
      return;
    }
    if (!st.workdirs.length) {
      $("agent-hint").textContent = "Добавьте хотя бы один каталог";
      return;
    }
    const cfg = {
      max_steps: parseInt($("agent-max-steps").value, 10) || 20,
      max_tokens: parseInt($("agent-max-tokens").value, 10) || 500000,
      // v0.4.4 (646a286d): бюджет контекста задачи (harvest-трим старых шагов)
      max_context_tokens: parseInt($("agent-max-context").value, 10) || 450000,
      rag_enabled: $("agent-rag").checked,
      rag_top_k: parseInt($("agent-rag-topk").value, 10) || 5,
      rerank: $("agent-rerank").checked,
      tools_allowed: selectedTools(),
    };
    const r = await api().agent_start(agentModelValue(), st.workdirs, task, cfg);
    if (!r.ok) {
      $("agent-hint").textContent = r.message || "не удалось запустить";
      return;
    }
    feed().innerHTML = "";
    st.toolRows = {};
    st.feedLog = [];
    addBlock("user", esc(task), task);
    setRunning(true);
    st.t0 = Date.now();
    poll();
  }

  async function poll() {
    let p;
    try {
      p = await api().agent_poll();
    } catch (e) {
      st.timer = setTimeout(poll, 500);
      return;
    }
    (p.events || []).forEach(renderEvent);
    if (p.running) {
      const sec = Math.round((Date.now() - st.t0) / 1000);
      $("agent-status").textContent = (p.status || "running") + " | " + sec + "s";
      st.timer = setTimeout(poll, 250);
    } else {
      setRunning(false);
      if (p.error) addBlock("error", "✗ " + esc(p.error));
      $("agent-status").textContent = "idle";
    }
  }


  /* =====================================================================
     v0.5.0 (199251a8): вкладка «Настройки» (S2/S7). Бэкэнд = agent_tab.py
     (settings_view/apply/save/repair + tools_pending/approve/reject/revoke)
     над v05_dev/kg_settings.py (черновик + атомарный save) и
     v05_dev/tools_pipeline.py (гейт человека по созданным инструментам).
     ===================================================================== */
  // 0.9.18 P-INT (HTQ a2b42ef8): имена БОЛЬШЕ не зашиты — берём из view бэкэнда
  // (settings_view().integrations = legacy-4 + произвольные из app_settings).
  // LEGACY4 — только чтобы не предлагать «× Удалить» для них (alias-инструменты).
  const SETTINGS_LEGACY_NAMES = ["jira", "confluence", "itcrm", "zabbix"];
  let SETTINGS_INTEG_NAMES = SETTINGS_LEGACY_NAMES.slice();

  // 0.9.18 P-CFG-DUMP (b): явная резервная копия config.json из app_settings.
  function configBackup() {
    const btn = $("set-backup");
    if (btn) btn.disabled = true;
    setSettingsStatus("готовлю резервную копию config.json…");
    const fn = api().save_backup;
    if (!fn) {
      setSettingsStatus("save_backup: метод ещё не добавлен бэкендом (0.9.18 P-CFG-DUMP)", true);
      if (btn) btn.disabled = false;
      return;
    }
    fn().then((r) => {
      if (btn) btn.disabled = false;
      if (!r || !r.ok) { setSettingsStatus((r && r.error) || "не сохранено", true); return; }
      setSettingsStatus("✓ резервная копия: " + (r.config_path || "") +
        " (защищено секретов: " + (r.protected || 0) + ")");
    }).catch((e) => {
      if (btn) btn.disabled = false;
      setSettingsStatus("save_backup: " + e, true);
    });
  }

  function bindConfigBackup() {
    if (window.__hiveCfgBackupBound) return;
    const btn = $("set-backup");
    if (!btn) return;
    window.__hiveCfgBackupBound = true;
    btn.addEventListener("click", () => configBackup());
  }

  function setSettingsStatus(msg, isErr) {
    const el = $("set-status");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = isErr ? "#f08080" : (msg ? "#7fd7c0" : "");
  }

  async function loadSettingsView() {
    let r;
    try { r = await api().settings_view(); } catch (e) {
      setSettingsStatus("settings_view: " + e, true); return;
    }
    if (!r || !r.ok) {
      setSettingsStatus(r && r.error ? r.error : "нет ответа бэкэнда", true);
      const br = $("settings-broken");
      if (br) { br.classList.remove("hidden");
        br.textContent = (r && r.error) ? "БЭКЕНД НАСТРОЕК НЕДОСТУПЕН: " + r.error
          + (r.v05_available === false
              ? " (каталог v05_dev не найден рядом с приложением?)" : "") : ""; }
      return;
    }
    st.settingsView = r.view || {};
    renderSettingsView(st.settingsView);
    /* 0.9.12 A1 */ loadPolicyPanel();   // панель #agent-policy жила только из мёртвой loadAgentSettings
  }

  function renderSettingsView(v) {
    const br = $("settings-broken");
    if (br) {
      if (v.config_broken) {
        br.classList.remove("hidden");
        br.textContent = "config.json повреждён: " + v.config_broken +
          " — нажмите «Починить config.json»";
      } else br.classList.add("hidden");
    }
    if ($("set-api-url")) $("set-api-url").value = v.api_url || "";
    if ($("set-token-mask")) $("set-token-mask").textContent =
      v.token_set ? ("сейчас: " + (v.token_mask || "")) : "не задан";
    // 0.8.1 (R6): селект «Модель (чат)» убран — модель чата выбирается на
    // первом экране (левая панель «Модели»)
    if ($("set-workdir")) $("set-workdir").value = (v.workdirs || [])[0] || "";
    // 0.9.14 п.6: масштаб шрифта (слайдер «Интерфейс»)
    // 0.9.16 P2: применить сохранённый font_scale СРАЗУ при отрисовке
    const _fs = (v.ui && v.ui.font_scale != null) ? v.ui.font_scale : 1.0;
    if ($("set-font-scale")) $("set-font-scale").value = _fs;
    applyFontScale(_fs);
    if ($("set-sqlite")) $("set-sqlite").value = v.sqlite_path || "";
    if ($("set-subdb") && typeof v.sub_db_path !== "undefined") $("set-subdb").value = v.sub_db_path || "";
    const lim = v.limits || {};
    if ($("set-max-steps")) $("set-max-steps").value = lim.max_steps || 20;
    if ($("set-max-tokens")) $("set-max-tokens").value = lim.max_tokens || 4096;
    if ($("set-max-cost")) $("set-max-cost").value = lim.max_cost_rub || "";
    if ($("set-max-minutes")) $("set-max-minutes").value = lim.max_minutes || "";
    if ($("set-readonly")) $("set-readonly").checked = !!lim.readonly_mode;
    // v0.5.2 (1f2e9eab s4, GO Q3): чекбокс «лимиты применяются» (по умолчанию выкл)
    if ($("set-limits-on")) $("set-limits-on").checked = !!lim.limits_enabled;
    // 0.9.4 (SOW HR 1ffb7aa0): порог рестарта longlive-цикла
    if ($("set-cycle-percent")) $("set-cycle-percent").value =
      (lim.cycle_restart_percent != null && lim.cycle_restart_percent !== "") ? lim.cycle_restart_percent : "";
    if ($("set-cycle-tokens")) $("set-cycle-tokens").value =
      lim.cycle_restart_tokens || "";
    // 0.8.1 (R3): устаревший S7 (set-mode/slots/чекбокс воркеров) удалён;
    // остался только выбор «логики работы агентов» (serial/peer2peer)
    renderOrchestration(v.modes || {});
    renderIntegrations(v.integrations || {});
    renderSettingsTools(v);
    renderToolsPending(v.agent_tools_pending || []);
    renderMcpServers(v.mcp_servers || []);   // 0.9.3 (47aa6c4c): экран расширений
    bindConfigBackup();   // 0.9.18 P-CFG-DUMP (b): кнопка «Сохранить резервную копию»
    renderPluginsStatus(v.plugins_status || {});   // 0.9.18 P-VIS: браузер/рабочий стол
    renderSkills(v.skills || [], v.skill_active || "");   // 0.9.3: навыки
    setSettingsStatus("");
  }

  function renderOrchestration(modes) {
    // 0.9.1 (HR 2deffcc6): логика peer-2-peer — ЕДИНСТВЕННАЯ и ПО УМОЛЧАНИЮ.
    // Селектор serial/peer2peer и лимит «Задач параллельно» удалены из UI;
    // бэкенду шлём mode=peer2peer без parallel_tasks (лимит упразднён).
    const nt = document.getElementById("set-orch-note");
    if (nt) {
      nt.textContent = (modes && modes.orchestration && modes.orchestration.note)
        || "агенты работают в формате peer-2-peer (как в основно́м контуре): задачи параллельно, лимита открытых задач нет";
    }
  }

/* 0.8.1 (R3, HR 1fe4d90e): renderModeSlots/renderWorkersCheckbox (устаревший
   S7) удалены вместе с секцией «Режим работы (S7)». */
  function renderIntegrations(integ) {
    const box = $("set-integrations");
    if (!box) return;
    box.innerHTML = "";
    integ = integ || {};
    // 0.9.18 P-INT: список = что вернул бэкэнд (legacy + произвольные).
    const names = Object.keys(integ).length ? Object.keys(integ) : SETTINGS_LEGACY_NAMES.slice();
    SETTINGS_INTEG_NAMES = names.slice();
    names.forEach((name) => {
      const blk = integ[name] || {};
      const row = document.createElement("div");
      row.className = "set-integ-row";
      row.innerHTML =
        "<h4>" + name + "</h4>" +
        '<label>URL <input class="set-integ-url" data-integ="' + name +
        '" type="text" placeholder="https://…"></label>' +
        '<label>Логин <input class="set-integ-user" data-integ="' + name +
        '" type="text"></label>' +
        '<label>Пароль/токен <span class="hint">' +
        (blk.password_set || blk.token_set ? ("сейчас: " + (blk.password_mask || blk.token_mask || "")) : "не задан") +
        '</span><input class="set-integ-secret" data-integ="' + name +
        '" type="password" placeholder="пусто = не менять"></label>';
      box.appendChild(row);
      row.querySelector(".set-integ-url").value = blk.url || "";
      row.querySelector(".set-integ-user").value = blk.user || "";
      // 0.9.18 P-INT: удаление произвольной интеграции (legacy-4 — нельзя).
      if (SETTINGS_LEGACY_NAMES.indexOf(name) < 0) {
        const del = document.createElement("button");
        del.type = "button";
        del.className = "btn-ghost";
        del.textContent = "× Удалить";
        del.title = "Удалить интеграцию из настроек (БД)";
        del.addEventListener("click", () => integrationRemove(name));
        row.appendChild(del);
      }
    });
    // 0.9.18 P-INT: добавление произвольной интеграции.
    const addRow = document.createElement("div");
    addRow.className = "set-integ-row";
    addRow.innerHTML = '<h4>Новая интеграция</h4>' +
      '<label>Имя <input id="set-integ-new" type="text" placeholder="a-z0-9_, 2..32 (например gitlab)"></label>' +
      '<button id="set-integ-add" class="btn-secondary" type="button">＋ Добавить интеграцию</button>' +
      ' <span id="set-integ-add-hint" class="hint"></span>';
    box.appendChild(addRow);
    const addBtn = $("set-integ-add");
    if (addBtn) addBtn.addEventListener("click", () => {
      const inp = $("set-integ-new");
      const hint = $("set-integ-add-hint");
      const nm = ((inp && inp.value) || "").trim().toLowerCase();
      if (!/^[a-z0-9_]{2,32}$/.test(nm)) {
        if (hint) { hint.textContent = "имя: только a-z0-9_ длиной 2..32"; }
        return;
      }
      const fn = api().integration_add;
      if (!fn) {
        if (hint) { hint.textContent = "метод integration_add ещё не добавлен бэкендом (0.9.18 P-INT)"; }
        return;
      }
      fn(nm).then((r) => {
        if (!r || !r.ok) { if (hint) { hint.textContent = (r && r.error) || "не добавлено"; } return; }
        if (inp) inp.value = "";
        if (hint) hint.textContent = "✓ добавлена: " + nm + " — заполните URL/логин/пароль и «Сохранить»";
        loadSettingsView();
      }).catch((e) => { if (hint) { hint.textContent = "integration_add: " + e; } });
    });
  }

  // 0.9.18 P-INT: удаление произвольной интеграции (подтверждение человека).
  function integrationRemove(name) {
    if (!window.confirm("Удалить интеграцию «" + name + "» из настроек?")) return;
    const fn = api().integration_remove;
    if (!fn) { setSettingsStatus("integration_remove: метод ещё не добавлен бэкендом (0.9.18 P-INT)", true); return; }
    fn(name).then((r) => {
      if (!r || !r.ok) { setSettingsStatus((r && r.error) || "не удалено", true); return; }
      setSettingsStatus("✓ интеграция «" + name + "» удалена — нажмите «Сохранить»");
      loadSettingsView();
    }).catch((e) => setSettingsStatus("integration_remove: " + e, true));
  }

  // 0.9.18 P-VIS: видимость подключаемых библиотек (браузер/рабочий стол).
  // Данные — settings_view().plugins_status (kg_settings.get_view, тихая неудача -> {}).
  function renderPluginsStatus(ps) {
    const box = $("set-plugins-status");
    if (!box) return;
    box.innerHTML = "";
    if (!ps || (!ps.browser && !ps.desktop)) {
      box.innerHTML = '<span class="hint">статус расширений недоступен (секция plugins_status пуста)</span>';
      return;
    }
    const b = ps.browser || {};
    const d = ps.desktop || {};
    const row = document.createElement("div");
    row.className = "set-integ-row";
    row.innerHTML =
      "<h4>Браузер <span class='hint'>" +
      (b.cdp_running
        ? ("подключён (CDP на 127.0.0.1:" + esc(String(b.attach_port || "")) + ")")
        : "не запущен") +
      (b.mode ? " · режим: " + esc(b.mode) : "") + "</span></h4>" +
      "<div class='hint'>attach: " + (b.allow_attach ? "разрешён" : "запрещён") +
      " · launch: " + (b.allow_launch ? "разрешён" : "запрещён") +
      " · человек запускает браузер с --remote-debugging-port — агент подключится</div>" +
      "<h4>Рабочий стол <span class='hint'>" +
      (d.available ? "доступен" : "недоступен") +
      (d.vision_model ? " · vision: " + esc(d.vision_model)
                      : " · vision-модель не задана") +
      "</span></h4>";
    box.appendChild(row);
  }

  // 0.9.3 (47aa6c4c): экран расширений MCP — единый реестр (без отдельной вкладки).
  // Статусы берутся из agent_settings().mcp_servers (statuses() моста); управление:
  // «Перезапустить» (сброс backoff) и вкл/выкл (mcp_restart / mcp_set_enabled JsApi).
  function renderMcpServers(list) {
    const box = $("set-mcp-servers");
    if (!box) return;
    box.innerHTML = "";
    if (!list.length) {
      box.innerHTML = '<span class="hint">MCP-серверы не настроены (config.json → секция «mcp», образец в config.example.json)</span>';
      return;
    }
    const stName = { disabled: "выключен", starting: "запуск…", initializing: "инициализация…",
      ready: "готов", restarting: "перезапуск", stopping: "остановка", stopped: "остановлен",
      failed: "ошибка" };
    list.forEach((s) => {
      const row = document.createElement("div");
      row.className = "set-integ-row";
      row.innerHTML =
        "<h4>" + esc(s.name || "") + " <span class='hint'>" +
        esc(stName[s.status] || s.status || "") +
        (s.tools != null ? " · инструментов: " + s.tools : "") +
        (s.hidden ? " (скрыто " + s.hidden + ")" : "") + "</span></h4>" +
        "<div class='hint'>" + esc(s.command || "") +
        (s.enabled ? "" : " · выключен") +
        (s.last_error ? " · " + esc(s.last_error) : "") + "</div>";
      const mk = (label, cls, fn) => {
        const b = document.createElement("button");
        b.className = cls; b.textContent = label;
        b.addEventListener("click", () => fn(s));
        row.appendChild(b);
      };
      mk(s.enabled ? "Выключить" : "Включить", "btn-secondary",
        async (srv) => {
          try {
            const r = await api().mcp_set_enabled(srv.name, !srv.enabled);
            if (r && r.ok) { loadSettingsView(); }
            else { alert((r && r.error) || "не удалось"); }
          } catch (e) { alert("mcp_set_enabled: " + e); }
        });
      mk("Перезапустить", "btn-secondary",
        async (srv) => {
          try {
            const r = await api().mcp_restart(srv.name);
            if (r && r.ok) { loadSettingsView(); }
            else { alert((r && r.error) || "не удалось"); }
          } catch (e) { alert("mcp_restart: " + e); }
        });
      box.appendChild(row);
    });
  }

  // 0.9.3 (47aa6c4c, вариант B): навыки — выбор профиля компетенции.
  // Карантин (danger-сканер/битый YAML) виден красным, Choosing запрещён.
  function renderSkills(list, active) {
    // 0.9.17 P6-UI: навыки рисуются на ОТДЕЛЬНОЙ вкладке «Навыки» (#sk-list);
    // #set-skills из настроек убран — инструменты / навыки / MCP не смешиваются.
    const box = $("sk-list") || $("set-skills");
    if (!box) return;
    box.innerHTML = "";
    if (!list.length) {
      box.innerHTML = '<span class="hint">Навыки не найдены: положите YAML-файлы навыков в каталог skills рядом с config.json</span>';
      return;
    }
    const kind = (q) => q ? (q.indexOf("danger") >= 0 ? "⛔ карантин: " + esc(q) : "⚠ " + esc(q)) : "";
    list.forEach((sk) => {
      const row = document.createElement("div");
      const locked = !!sk.quarantine;
      const isOn = !locked && (active === sk.name);
      // 0.9.14 п.9: скиллы — не жёлтые (set-skill-row); активный = accent,
      // заблокированный = приглушён (кнопка-замок видна, причина в title)
      row.className = "set-skill-row" + (locked ? " locked" : "") + (isOn ? " active" : "");
      row.innerHTML =
        "<h4>" + esc(sk.name || "") +
        (isOn ? " ✓" : "") +
        (locked ? " <span class='hint' style='color:#f08080'>" + kind(sk.quarantine) + "</span>" : "") +
        "</h4>" +
        "<div class='hint'>" + esc(sk.description || "") +
        ((sk.levels && sk.levels.length) ? " · уровни: " + esc(sk.levels.join(", ")) : "") +
        ((sk.tools_allow && sk.tools_allow.length) ? " · инструменты: " + esc(sk.tools_allow.join(", ")) : "") +
        "</div>" +
        // 0.9.17 P6-UI: путь к каталогу навыка (skills/<name>/SKILL.md + references/, scripts/)
        ((sk.dir || sk.path) ? "<div class='hint'>каталог: " + esc(sk.dir || sk.path) + "</div>" : "");
      if (!locked) {
        const b = document.createElement("button");
        b.className = "btn-secondary";
        b.textContent = isOn ? "Снять навык" : "Сделать активным";
        b.addEventListener("click", async () => {
          try {
            const r = await api().agent_skill_set(isOn ? "" : sk.name);
            if (r && r.ok) { loadSettingsView(); loadSkillsTab(); }
            else { alert((r && r.message) || "не удалось"); }
          } catch (e) { alert("agent_skill_set: " + e); }
        });
        row.appendChild(b);
        // 0.9.17 P6-UI: read-only просмотр SKILL.md + удаление каталога навыка
        const rb = document.createElement("button");
        rb.className = "btn-ghost";
        rb.textContent = "SKILL.md";
        rb.title = "read-only просмотр SKILL.md";
        rb.addEventListener("click", () => skillRead(sk.name));
        row.appendChild(rb);
        const db = document.createElement("button");
        db.className = "btn-ghost";
        db.textContent = "Удалить";
        db.title = "удалить каталог навыка";
        db.addEventListener("click", () => skillDelete(sk.name));
        row.appendChild(db);
      } else {
        // 0.9.14 п.9: заблокированный навык НЕ исчезает — кнопка-замок с причиной
        const lb = document.createElement("button");
        lb.className = "btn-ghost";
        lb.disabled = true;
        lb.textContent = "⛔ заблокирован";
        lb.title = "причина: " + (sk.quarantine || "неизвестно");
        row.appendChild(lb);
        // 0.9.17 P6-UI: карантинный навык виден, SKILL.md можно посмотреть (read-only)
        const rb2 = document.createElement("button");
        rb2.className = "btn-ghost";
        rb2.textContent = "SKILL.md";
        rb2.title = "read-only просмотр SKILL.md";
        rb2.addEventListener("click", () => skillRead(sk.name));
        row.appendChild(rb2);
      }
      box.appendChild(row);
    });
  }

  /* ---------------- 0.9.17 P6-UI: вкладка «Навыки (Skills)» ---------------- */
  // Список — существующий bridge api().settings_view() -> view.skills (тот же,
  // что рисовал раздел «Навыки» в настройках). Операции с каталогом навыка —
  // ОПЦИОНАЛЬНЫЕ методы моста (key_dsf4, ЦИКЛ-4): skills_dir(), skill_read(name),
  // skill_create_example(kind), skill_add_dir(), skill_delete(name), skills_dir_open().
  // Метода нет -> подсказка человеку, вкладка продолжает работать.
  function skillsHint(msg, bad) {
    const el = $("sk-hint");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = bad ? "#e05d5d" : "";
  }

  function skillsApi(name) {
    try {
      const a = api();
      return (a && typeof a[name] === "function") ? a[name].bind(a) : null;
    } catch (e) { return null; }
  }

  async function loadSkillsTab() {
    let r;
    try { r = await api().settings_view(); }
    catch (e) { skillsHint("settings_view: " + e, true); return; }
    if (!r || !r.ok) { skillsHint((r && r.error) || "нет ответа бэкенда", true); return; }
    const v = r.view || {};
    st.settingsView = v;
    renderSkills(v.skills || [], v.skill_active || "");
    const dirIn = $("sk-dir");
    const fnDir = skillsApi("skills_dir");
    if (fnDir) {
      try {
        const d = await fnDir();
        if (d && d.ok && dirIn) dirIn.value = d.dir || d.path || "";
      } catch (e) { /* путь не критичен */ }
    } else if (dirIn && !dirIn.value) {
      dirIn.placeholder = "(метод skills_dir появится в бэкенде 0.9.17 ЦИКЛ-4)";
    }
    skillsHint("");
  }

  async function skillRead(name) {
    const fn = skillsApi("skill_read");
    const view = $("sk-view");
    const pth = $("sk-view-path");
    if (!fn) { skillsHint("просмотр SKILL.md: метод skill_read ещё не добавлен бэкендом (ЦИКЛ-4)", true); return; }
    let r;
    try { r = await fn(name); } catch (e) { skillsHint("skill_read: " + e, true); return; }
    if (!r || !r.ok) { skillsHint((r && r.error) || "не прочитано", true); return; }
    if (pth) pth.textContent = r.path || "";
    if (view) view.textContent = r.text || "(пусто)";
    skillsHint("SKILL.md прочитан (read-only)");
  }

  async function skillCreateExample(kind) {
    const fn = skillsApi("skill_create_example");
    if (!fn) { skillsHint("создание примера: метод skill_create_example ещё не добавлен бэкендом (ЦИКЛ-4)", true); return; }
    let r;
    try { r = await fn(kind); } catch (e) { skillsHint("skill_create_example: " + e, true); return; }
    if (!r || !r.ok) { skillsHint((r && r.error) || "не создан", true); return; }
    skillsHint("✓ пример «" + kind + "» создан: " + (r.dir || r.name || ""));
    loadSkillsTab();
  }

  async function skillAddDir() {
    const fn = skillsApi("skill_add_dir");
    if (!fn) { skillsHint("добавление каталога: метод skill_add_dir ещё не добавлен бэкендом (ЦИКЛ-4)", true); return; }
    let r;
    try { r = await fn(); } catch (e) { skillsHint("skill_add_dir: " + e, true); return; }
    if (!r || !r.ok) { skillsHint((r && r.error) || "каталог не добавлен", true); return; }
    skillsHint("✓ каталог навыка добавлен: " + (r.name || r.dir || ""));
    loadSkillsTab();
  }

  async function skillDelete(name) {
    const fn = skillsApi("skill_delete");
    if (!fn) { skillsHint("удаление: метод skill_delete ещё не добавлен бэкендом (ЦИКЛ-4)", true); return; }
    if (!window.confirm("Удалить каталог навыка «" + name + "»?")) return;
    let r;
    try { r = await fn(name); } catch (e) { skillsHint("skill_delete: " + e, true); return; }
    if (!r || !r.ok) { skillsHint((r && r.error) || "не удалён", true); return; }
    skillsHint("✓ навык «" + name + "» удалён");
    loadSkillsTab();
  }

  // 0.9.18 P-SKILLS-DIR: инициализация каталога навыков человека.
  function skillsInit() {
    const hint = $("sk-init-hint");
    const setHint = (t, isErr) => {
      if (!hint) return;
      hint.textContent = t || "";
      hint.style.color = isErr ? "#f08080" : "";
    };
    const fn = skillsApi("skills_init");
    if (!fn) { setHint("инициализация: метод skills_init ещё не добавлен бэкендом (0.9.18)", true); return; }
    setHint("выберите каталог навыков в диалоге…");
    fn(true).then((r) => {
      if (!r || !r.ok) { setHint((r && r.error) || "не инициализировано", true); return; }
      const d = $("sk-dir");
      if (d) d.value = r.dir || "";
      setHint("✓ каталог " + (r.dir || "") + (r.created && r.created.length
        ? ("; созданы примеры: " + r.created.join(", ")) : "") + " — нажмите «Сохранить»");
      loadSkillsTab();
    }).catch((e) => setHint("skills_init: " + e, true));
  }

  function initSkillsTab() {
    if (window.__hiveSkillsTabInit) return;
    window.__hiveSkillsTabInit = true;
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("sk-refresh", "click", () => loadSkillsTab());
    on("sk-ex-security", "click", () => skillCreateExample("security"));
    on("sk-ex-doc-writer", "click", () => skillCreateExample("doc_writer"));
    on("sk-ex-postgres-expert", "click", () => skillCreateExample("postgres_expert"));
    on("sk-add-dir", "click", () => skillAddDir());
    on("sk-init", "click", () => skillsInit());   // 0.9.18 P-SKILLS-DIR
    on("sk-dir-open", "click", async () => {
      const fn = skillsApi("skills_dir_open");
      if (!fn) { skillsHint("открытие каталога: метод skills_dir_open ещё не добавлен бэкендом (ЦИКЛ-4)", true); return; }
      try { await fn(); } catch (e) { skillsHint("skills_dir_open: " + e, true); }
    });
    on("set-skills-goto", "click", () => {
      const btn = document.querySelector('.tab[data-tab="skills"]');
      if (btn) btn.click();
    });
  }

  /* ---------------- 0.9.18 P-MCP: вкладка «MCP» ---------------- */
  // Данные — settings_view().mcp_servers (тот же bridge, что рисовал раздел
  // «MCP-серверы» в настройках). Операции — ОПЦИОНАЛЬНЫЕ методы моста:
  // mcp_add(name, transport, command, url, args), mcp_remove(name),
  // mcp_set_enabled(name, enabled), mcp_restart(name). Метода нет -> подсказка.
  function mcpHint(msg, bad) {
    const el = $("mcp-hint");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = bad ? "#e05d5d" : "";
  }

  function mcpApi(name) {
    try {
      const a = api();
      return (a && typeof a[name] === "function") ? a[name].bind(a) : null;
    } catch (e) { return null; }
  }

  async function loadMcpTab() {
    let r;
    try { r = await api().settings_view(); }
    catch (e) { mcpHint("settings_view: " + e, true); return; }
    if (!r || !r.ok) { mcpHint((r && r.error) || "нет ответа бэкенда", true); return; }
    const v = r.view || {};
    st.settingsView = v;
    renderMcpTab(v.mcp_servers || []);
    mcpHint("");
  }

  function renderMcpTab(list) {
    const box = $("mcp-list");
    if (!box) return;
    box.innerHTML = "";
    if (!list.length) {
      box.innerHTML = '<span class="hint">MCP-серверы не настроены — добавьте ниже (name, transport stdio|http, command/url, args)</span>';
      return;
    }
    const stName = { disabled: "выключен", starting: "запуск…", initializing: "инициализация…",
      ready: "готов", restarting: "перезапуск", stopping: "остановка", stopped: "остановлен",
      failed: "ошибка" };
    list.forEach((s) => {
      const row = document.createElement("div");
      row.className = "set-integ-row";
      row.innerHTML =
        "<h4>" + esc(s.name || "") + " <span class='hint'>" +
        esc(stName[s.status] || s.status || "") +
        (s.tools != null ? " · инструментов: " + s.tools : "") +
        (s.hidden ? " (скрыто " + s.hidden + ")" : "") + "</span></h4>" +
        "<div class='hint'>" + esc(s.command || "") +
        (s.enabled ? "" : " · выключен") +
        (s.last_error ? " · " + esc(s.last_error) : "") + "</div>";
      const mk = (label, cls, fn) => {
        const b = document.createElement("button");
        b.className = cls; b.type = "button"; b.textContent = label;
        b.addEventListener("click", () => fn(s));
        row.appendChild(b);
      };
      mk(s.enabled ? "Выключить" : "Включить", "btn-secondary", async (srv) => {
        const fn = mcpApi("mcp_set_enabled");
        if (!fn) { mcpHint("mcp_set_enabled: метод моста не найден", true); return; }
        try {
          const r = await fn(srv.name, !srv.enabled);
          if (r && r.ok) { loadMcpTab(); } else { mcpHint((r && r.error) || "не удалось", true); }
        } catch (e) { mcpHint("mcp_set_enabled: " + e, true); }
      });
      mk("Перезапустить", "btn-secondary", async (srv) => {
        const fn = mcpApi("mcp_restart");
        if (!fn) { mcpHint("mcp_restart: метод моста не найден", true); return; }
        try {
          const r = await fn(srv.name);
          if (r && r.ok) { loadMcpTab(); } else { mcpHint((r && r.error) || "не удалось", true); }
        } catch (e) { mcpHint("mcp_restart: " + e, true); }
      });
      mk("✕ Удалить", "btn-ghost", async (srv) => {
        if (!window.confirm("Удалить MCP-сервер «" + (srv.name || "") + "»?")) return;
        const fn = mcpApi("mcp_remove");
        if (!fn) { mcpHint("mcp_remove: метод моста ещё не добавлен бэкендом (0.9.18 P-MCP)", true); return; }
        try {
          const r = await fn(srv.name);
          if (r && r.ok) { mcpHint("✓ сервер «" + srv.name + "» удалён"); loadMcpTab(); }
          else { mcpHint((r && r.error) || "не удалён", true); }
        } catch (e) { mcpHint("mcp_remove: " + e, true); }
      });
      box.appendChild(row);
    });
  }

  async function mcpAddFromUI() {
    const name = (($("mcp-name") || {}).value || "").trim();
    const transport = (($("mcp-transport") || {}).value || "stdio").trim();
    const command = (($("mcp-command") || {}).value || "").trim();
    const url = (($("mcp-url") || {}).value || "").trim();
    const argsRaw = (($("mcp-args") || {}).value || "").trim();
    if (!name) { mcpHint("введите имя MCP-сервера", true); return; }
    const fn = mcpApi("mcp_add");
    if (!fn) { mcpHint("mcp_add: метод моста ещё не добавлен бэкендом (0.9.18 P-MCP)", true); return; }
    const args = argsRaw ? argsRaw.split(/\s+/) : [];
    let r;
    try { r = await fn(name, transport, command, url, args); }
    catch (e) { mcpHint("mcp_add: " + e, true); return; }
    if (!r || !r.ok) { mcpHint((r && r.error) || "не добавлен", true); return; }
    mcpHint("✓ сервер «" + name + "» сохранён (hot-reload ≤1.5 с)");
    loadMcpTab();
  }

  function initMcpTab() {
    if (window.__hiveMcpTabInit) return;
    window.__hiveMcpTabInit = true;
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("mcp-refresh", "click", () => loadMcpTab());
    on("mcp-add", "click", () => mcpAddFromUI());
    on("set-mcp-goto", "click", () => {
      const btn = document.querySelector('.tab[data-tab="mcp"]');
      if (btn) btn.click();
    });
  }

  function renderSettingsTools(v) {
    const box = $("set-tools-list");
    if (!box) return;
    const all = v.tools_all || [];
    const allowed = v.tools_allowed || [];
    box.innerHTML = "";
    all.forEach((t) => {
      const on = allowed.length === 0 ? true : allowed.indexOf(t) >= 0;
      const lab = document.createElement("label");
      lab.className = "agent-tool";
      lab.innerHTML = '<input type="checkbox" value="' + esc(t) + '"' +
        (on ? " checked" : "") + ">" + esc(t);
      box.appendChild(lab);
    });
    const allBox = $("set-tools-all");
    if (allBox) allBox.checked = allowed.length === 0;
  }

  function renderToolsPending(items) {
    const box = $("set-tools-pending");
    if (!box) return;
    box.innerHTML = "";
    if (!items.length) {
      box.innerHTML = '<span class="hint">нет созданных инструментов (агент создаёт их через tool_draft→selftest→propose)</span>';
      return;
    }
    items.forEach((it) => {
      const row = document.createElement("div");
      row.className = "set-pending-row";
      const meta = (it.status || "pending") + " | " + (it.purpose || it.file || "") +
        (it.sha256_16 ? " | sha:" + it.sha256_16 : "");
      row.innerHTML = "<strong>" + esc(it.name || "") + "</strong>" +
        '<span class="pending-meta">' + esc(meta) + "</span>";
      const mk = (label, cls, fn) => {
        const b = document.createElement("button");
        b.className = cls; b.textContent = label;
        b.addEventListener("click", () => fn(it));
        row.appendChild(b);
      };
      if (it.status === "pending") {
        mk("✓ Одобрить", "btn-primary", (x) => toolsDecide(x, "tools_approve", "одобрить"));
        mk("✗ Отклонить", "btn-ghost", (x) => toolsDecide(x, "tools_reject", "отклонить"));
      } else if (it.status === "approved") {
        mk("↩ Отозвать", "btn-ghost", (x) => toolsDecide(x, "tools_revoke", "отозвать"));
      }
      box.appendChild(row);
    });
  }

  async function toolsDecide(it, method, verb) {
    if (!window.confirm("Вы уверены, что хотите " + verb + " инструмент «" +
        (it.name || "") + "»?")) return;
    let r;
    try { r = await api()[method](it.name || ""); } catch (e) {
      setSettingsStatus(method + ": " + e, true); return;
    }
    if (r && r.ok) {
      setSettingsStatus("✓ " + (it.name || "") + " " + verb + "о");
      loadSettingsView();
    } else {
      setSettingsStatus(method + ": " + ((r && r.error) || "ошибка"), true);
    }
  }

  function collectSettingsPayload() {
    const v = st.settingsView || {};
    const p = {};
    const url = ($("set-api-url") || {}).value || "";
    if (url.trim()) p.api_url = url.trim();
    const tok = ($("set-token") || {}).value || "";
    if (tok.trim()) p.token = tok.trim();
    // 0.8.1 (R6): «Модель (чат)» из настроек убрана — не шлём model.chat_model
    const wd = ($("set-workdir") || {}).value || "";
    if (wd.trim()) p.workdirs = [wd.trim()];
    const sq = ($("set-sqlite") || {}).value || "";
    if (sq.trim()) p.sqlite_path = sq.trim();
    // 0.8.5 P1: суб-БД саб-агентов
    const sub = ($("set-subdb") || {}).value || "";
    if (sub.trim()) p.sub_db_path = sub.trim();
    const lim = {};
    const ms = parseInt(($("set-max-steps") || {}).value, 10);
    if (!isNaN(ms)) lim.max_steps = ms;
    const mt = parseInt(($("set-max-tokens") || {}).value, 10);
    if (!isNaN(mt)) lim.max_tokens = mt;
    const mc = ($("set-max-cost") || {}).value || "";
    if (mc.trim()) lim.max_cost_rub = parseInt(mc, 10) || null;
    const mm = ($("set-max-minutes") || {}).value || "";
    if (mm.trim()) lim.max_minutes = parseInt(mm, 10) || null;
    if ($("set-readonly")) lim.readonly_mode = $("set-readonly").checked;
    // s4 (GO Q3): отправляем флаг всегда — «снять отметку» тоже изменение
    if ($("set-limits-on")) lim.limits_enabled = $("set-limits-on").checked;
    // 0.9.4 (SOW HR 1ffb7aa0): порог рестарта longlive-цикла
    const cp = (($("set-cycle-percent") || {}).value || "").trim();
    if (cp) lim.cycle_restart_percent = parseInt(cp, 10);
    const ct = (($("set-cycle-tokens") || {}).value || "").trim();
    if (ct) lim.cycle_restart_tokens = parseInt(ct, 10);
    if (Object.keys(lim).length) p.limits = lim;
    // 0.9.14 п.6: масштаб шрифта — всегда отправляем (0.5-2.0, шаг 0.05)
    const fs = parseFloat(($("set-font-scale") || {}).value);
    if (!isNaN(fs)) p.ui = { font_scale: Math.min(2.0, Math.max(0.5, fs)) };
    // 0.8.1 (R3): секция modes (S7) удалена — payload больше не несёт modes
    // v0.5.3 (HTQ fc3aa491): логика работы агентов -> секция orchestration
    // 0.9.1: peer2peer — фикс (селектора больше нет); лимит parallel_tasks не отправляем (упразднён по SOW)
    p.orchestration = { mode: "peer2peer" };
    // инструменты: пустой allowlist = все (v0.3.0); apply_payload пропускает [],
    // поэтому «все» отправляем явным полным списком
    const boxes = Array.prototype.slice.call(
      (document.querySelector("#set-tools-list") || {}).querySelectorAll ?
      document.querySelectorAll("#set-tools-list input[type=checkbox]") : []);
    if (boxes.length) {
      const on = boxes.filter((b) => b.checked).map((b) => b.value);
      const all = (st.settingsView || {}).tools_all || [];
      p.tools_allowed = (on.length === boxes.length) ? all : on;
    }
    return p;
  }

  function collectIntegChanges() {
    const out = [];
    document.querySelectorAll(".set-integ-url").forEach((u) => {
      const name = u.dataset.integ;
      const user = document.querySelector('.set-integ-user[data-integ="' + name + '"]').value;
      const sec = document.querySelector('.set-integ-secret[data-integ="' + name + '"]').value;
      if ((u.value || "").trim() || (user || "").trim() || (sec || "").trim()) {
        out.push({ name: name, url: (u.value || "").trim(),
                   user: (user || "").trim(), password: (sec || "").trim() });
      }
    });
    return out;
  }

  async function settingsApply() {
    if (!st.settingsView) { loadSettingsView(); return; }
    setSettingsStatus("применяю…");
    try {
      for (const ic of collectIntegChanges()) {
        const r = await api().settings_apply({ integration: ic });
        if (!r || !r.ok) {
          setSettingsStatus("✗ integration:" + ic.name + ": " +
            ((r && r.error) || "ошибка"), true);
          return;
        }
      }
      const p = collectSettingsPayload();
      if (!Object.keys(p).length) { setSettingsStatus("нечего применить"); return; }
      const r = await api().settings_apply(p);
      if (!r || !r.ok) { setSettingsStatus("✗ " + ((r && r.error) || "ошибка"), true); return; }
      const parts = [];
      if (r.applied && r.applied.length) parts.push("применено: " + r.applied.join(", "));
      if (r.dirty && r.dirty.length) parts.push("черновик: " + r.dirty.join(", "));
      setSettingsStatus((parts.join(" | ")) || "применено");
      loadSettingsView();
    } catch (e) { setSettingsStatus("✗ " + e, true); }
  }

  async function settingsSave() {
    // 0.9.7 (d7152571, жалоба 1 «лимит не сохраняется»): «Сохранить в
    // config.json» ДОЛЖЕН сам собрать поля формы и применить их (как кнопка
    // «Применить (черновик)») — раньше без нажатия «Применить» кнопка
    // сохраняла ТОЛЬКО черновик и молча отвечала «нет изменений».
    setSettingsStatus("сохраняю…");
    try {
      for (const ic of collectIntegChanges()) {
        const ra = await api().settings_apply({ integration: ic });
        if (!ra || !ra.ok) {
          setSettingsStatus("✗ integration:" + ic.name + ": " +
            ((ra && ra.error) || "ошибка"), true);
          return;
        }
      }
      const p = collectSettingsPayload();
      if (Object.keys(p).length) {
        const ra = await api().settings_apply(p);
        if (!ra || !ra.ok) { setSettingsStatus("✗ " + ((ra && ra.error) || "ошибка"), true); return; }
      }
      const r = await api().settings_save();
      if (!r || !r.ok) { setSettingsStatus("✗ " + ((r && r.error) || "ошибка"), true); return; }
      setSettingsStatus(r.saved
        ? "✓ сохранено: " + (r.keys || []).join(", ")
        : r.reason || "без изменений");
      // 0.9.14 п.1 (HR 2ad4c479): какие из сохранённых настроек потребуют перезапуска
      const rr = (r && r.restart_required) || [];
      const ban = $("set-restart-banner");
      if (ban) {
        if (rr.length) {
          $("set-restart-text").textContent =
            "⚠ Требуются перезапуск, чтобы вступить в силу: " + rr.join(", ") +
            " (в остальном изменения уже активны)";
          ban.classList.remove("hidden");
          const btn = $("set-restart-btn");
          if (btn) btn.onclick = async () => {
            btn.disabled = true;
            btn.textContent = "Перезапуск…";
            try { await api().app_restart(); } catch (e) { /* процесс уходит */ }
          };
        } else {
          ban.classList.add("hidden");
        }
      }
      loadSettingsView();
    } catch (e) { setSettingsStatus("✗ " + e, true); }
  }

  async function settingsRepair() {
    if (!window.confirm("Починить config.json (удалит комментарии/битые места, " +
        "сделает бэкап)?")) return;
    setSettingsStatus("чиню…");
    try {
      const r = await api().settings_repair();
      if (!r || !r.ok) { setSettingsStatus("✗ " + ((r && r.error) || "ошибка"), true); return; }
      setSettingsStatus(r.repaired
        ? "✓ починено: " + ((r.fixes || []).join("; ") || "без правок")
        : (r.reason || "без изменений"));
      loadSettingsView();
    } catch (e) { setSettingsStatus("✗ " + e, true); }
  }

  function applyFontScale(val) {
    const v = Math.min(2.0, Math.max(0.5, parseFloat(val) || 1.0));
    document.documentElement.style.setProperty("--fs", String(v));
    // 0.9.16 P2: подпись масштаба держим актуальной
    const _fsLab = $("set-font-scale-val");
    if (_fsLab) _fsLab.textContent = v.toFixed(2) + "×";
    if (st.settingsView) {
      st.settingsView.ui = Object.assign({}, st.settingsView.ui, { font_scale: v });
    }
    return v;
  }

  function initSettings() {
    if (window.__hiveSettingsInit) return;
    window.__hiveSettingsInit = true;
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    // 0.9.14 п.6: слайдер масштаба шрифта — live (без сохранения) + persist при «Сохранить»
    on("set-font-scale", "input", function () { applyFontScale(this.value); });
    on("set-apply", "click", settingsApply);
    on("set-save", "click", settingsSave);
    on("set-repair", "click", settingsRepair);
    // 0.8.1 (R3): обработчик set-mode удалён вместе с секцией S7
    on("set-workdir-pick", "click", async () => {
      let r;
      try { r = await api().agent_pick_workdirs(); } catch (e) { return; }
      if (r && r.ok && r.paths && r.paths.length) {
        if ($("set-workdir")) $("set-workdir").value = r.paths[0];
      }
    });
  }


  /* ---------------- экран «Задачи» (v0.5.2, 1f2e9eab; п.5 приёмки 199251a8) --------
     Опрос только пока вкладка видима (2 с) и форму не перерисовываем — иначе
     сбивается ввод человека. Состояние держим в модульной st: глобалки для этого UI
     не существует, и обращение к выдуманной глобальной переменной в renderModeSlots
     как раз и лишило человека выбора модели (фикс a09c7af). Имена методов сверены с
     agent_tab._JS_METHODS. */
  const TASK_DONE_STATUSES = ["done", "failed"];
  const TASK_STATUS_LABEL = {
    wait: "в очереди", new: "в очереди", in_progress: "работает",
    waiting_human: "ждёт ответа", need_confirm_close: "ждет закрытия",
    done: "закрыта", failed: "ошибка",
  };

  function tasksHint(msg, bad) {
    const el = $("tk-hint");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = bad ? "#e05d5d" : "";
  }

  function taskVal(id) {
    const el = $(id);
    return el ? String(el.value == null ? "" : el.value).trim() : "";
  }

  function startTasksPolling() {
    if (!st.kaPollTimer) { /* ka_g29_poll_cursor */
      st.kaSinceId = st.kaSinceId || 0;
      st.kaPollTimer = setInterval(() => {
        const vis = ["tab-tasks", "tab-backlog", "tab-archive"].some((id) => {
          const q = $(id); return q && !q.classList.contains("hidden"); });
        if (!vis || !(window.pywebview && window.pywebview.api)) return;
        try {
          api().agent_poll(null, st.kaSinceId).then((p) => {
            (p.events || []).forEach(renderEvent);
            if (p.next_since_id != null) st.kaSinceId = p.next_since_id;
          });
        } catch (e) {}
      }, 800);
    }

    if (st.tasksTimer) return;
    st.tasksTimer = setInterval(() => {
      const p = $("tab-tasks");
      // 0.9.1: опрос идёт пока видна ЛЮБАЯ из задачных панелей (tasks/backlog/archive)
      const boardVisible = ["tab-tasks", "tab-backlog", "tab-archive"].some((id) => {
        const q = $(id);
        return q && !q.classList.contains("hidden");
      });
      if (!boardVisible) { stopTasksPolling(); return; }
      loadTasksView(true);
    }, 2000);
  }

  function stopTasksPolling() {
    if (!st.tasksTimer) return;
    clearInterval(st.tasksTimer);
    st.tasksTimer = null;
  }

  /* ---- 0.8.5 s5a (key_alfa): беклог + архив (GO человека 27.12, HR 71aa00f8) ---- */
function renderBacklog(rows) {
    const tb = $("tk-backlog");
    if (!tb) return;
    if (!rows.length) { tb.innerHTML = '<tr><td colspan="7" class="hint">беклог пуст</td></tr>'; return; }
    tb.innerHTML = "";
    rows.forEach((t) => {
        const tr = document.createElement("tr");
        tr.innerHTML = "<td>" + esc(t.id) + "</td>" +
            "<td>" + esc(t.title || "") + "</td>" +
            "<td>" + esc(t.level || "") + "</td>" +
            "<td>" + esc(String(t.priority == null ? "" : t.priority)) + "</td>" +
            "<td>" + esc(t.backlog_source || "human") + "</td>" +
            "<td>" + esc(t.backlog_created_at || t.created_at || "") + "</td>";
        const td = document.createElement("td");
        const b = document.createElement("button");
        b.className = "btn-primary"; b.type = "button"; b.textContent = "В работу →";
        b.title = "перенести задачу из беклога в доску (status -> new)";
        b.addEventListener("click", async () => {
            try {
                const r = await api().backlog_to_board(t.id);
                if (!r || !r.ok) { tasksHint((r && r.error) || "не перенесено", true); return; }
                tasksHint("задача #" + t.id + " -> доска");
                loadTasksView(true);
            } catch (e) { tasksHint("backlog_to_board: " + e, true); }
        });
        td.appendChild(b); tr.appendChild(td); tb.appendChild(tr);
    });
}

function renderArchive(rows) {
    const tb = $("tk-archive");
    if (!tb) return;
    if (!rows.length) { tb.innerHTML = '<tr><td colspan="6" class="hint">архив пуст</td></tr>'; return; }
    tb.innerHTML = "";
    rows.forEach((t) => {
        const tr = document.createElement("tr");
        tr.innerHTML = "<td>" + esc(t.id) + "</td>" +
            "<td>" + esc(t.kind === "hr_stale" ? "HR>24ч" : "задача") + "</td>" +
            "<td>" + esc(String(t.title || "").slice(0, 120)) + "</td>" +
            "<td>" + esc(t.status || "") + "</td>" +
            "<td>" + esc(t.created_at || "") + "</td>" +
            "<td>" + esc(t.finished_at || "") + "</td>";
        tb.appendChild(tr);
    });
}

async function backlogAddFromUI() {
    const title = taskVal("bl-title");
    const source = taskVal("bl-source") || "human";
    if (!title) { tasksHint("введите название задачи беклога", true); return; }
    try {
        const r = await api().backlog_add({
            title: title, prompt: title, source: source, level: "basic", priority: 5
        });
        if (!r || !r.ok) { tasksHint((r && r.error) || "не добавлено", true); return; }
        tasksHint("задача #" + r.id + " -> беклог");
        const ti = document.getElementById("bl-title");
        if (ti) ti.value = "";
        loadTasksView(true);
    } catch (e) { tasksHint("backlog_add: " + e, true); }
}

async function loadTasksView(silent) {
    let r;
    try { r = await api().task_view(); }
    catch (e) {
      if (!silent) tasksHint("task_view: " + e, true);
      return;
    }
    const br = $("tk-broken");
    if (!r || !r.ok) {
      if (br) {
        br.classList.remove("hidden");
        br.textContent = "ОЧЕРЕДЬ НЕДОСТУПНА: " + ((r && r.error) || "нет ответа бэкенда") +
          (r && r.v05_available === false ? " (каталог v05_dev не найден рядом с приложением?)" : "");
      }
      return;
    }
    if (br) { br.classList.add("hidden"); br.textContent = ""; }
    if (r.store_err && br) {
      br.classList.remove("hidden");
      br.textContent = "БД клиента недоступна: " + r.store_err + " — очередь задач не работает";
    }
    renderTasksView(r);
  }

  function renderTasksView(v) {
    st.tasks = { board: v.board || [], questions: v.questions || [], sleep: v.sleep || {} };
    const cnt = $("tk-count");
    if (cnt) {
      const board = v.board || [];
      // ВАЖНО: сравнение индекса с >=0 и оператор ! дают разный смысл — считаем явно.
      const open = board.filter((t) => TASK_DONE_STATUSES.indexOf(t.status) < 0).length;
      cnt.textContent = " · открытых: " + open + ", всего: " + board.length;
    }
    const sl = $("tk-sleep");
    if (sl) {
      const s = v.sleep || {};
      const bits = [];
      if (s.sleeping) bits.push("агент спит до " + (s.wake_at || "?"));
      else bits.push("агент не спит");
      if (s.need_work) bits.push("есть работа");
      if (s.reason) bits.push("причина: " + s.reason);
      bits.push(v.has_open_work ? "есть открытые задачи/вопросы" : "открытых задач нет");
      if (v.agent_running) bits.push("агент сейчас выполняет задачу");
      sl.textContent = bits.join(" · ");
    }
    const wake = $("tk-wake");
    if (wake) wake.disabled = !(v.sleep || {}).sleeping;
    const eng = $("tk-engine");   // 0.9.8 S3 (индикатор движка)
    const engBtn = $("tk-engine-start");
    if (eng) {
      const e = v.engine || {};
      let t = "движок: ";
      if (e.up) {
        t += "РАБОТАЕТ (активных: " + (e.running || 0) + ", в очереди: " +
             (e.queued || 0) + ", парал.: " + (e.max_parallel || 0) + ")";
      } else {
        t += "НЕ ЗАПУЩЕН" + (e.error ? " — " + e.error : "");
      }
      eng.textContent = t;
    }
    if (engBtn) {
      engBtn.disabled = !!((v.engine || {}).up);
      engBtn.title = ((v.engine || {}).up)
        ? "движок уже работает" : "поднять движок peer-2-peer";
    }
    renderTaskQuestions(v.questions || []);
    renderTaskBoard(v.board || []);
    renderBacklog(v.backlog || []);
    renderArchive(v.archive_stale || []);
  }

  // 0.9.19 FIX-2 (P2): краткая строка вопроса для <summary> (1 строка, <=80 симв.).
  function _tkOneLine(s, n) {
    const t = String(s == null ? "" : s).replace(/\s+/g, " ").trim();
    const lim = n || 80;
    return t.length > lim ? t.slice(0, lim) + "…" : t;
  }

  function renderTaskQuestions(items) {
    const box = $("tk-questions");
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<span class="hint">нет открытых вопросов</span>';
      return;
    }
    // 0.9.19 FIX-1 (P1): поллинг task_view (2 с) перерисовывает блок вопросов
    // целиком -> введённый, но не отправленный текст «Ваш ответ» исчезал.
    // Снимаем черновики ДО box.innerHTML="" и возвращаем их после создания input.
    st.tkAnsDrafts = st.tkAnsDrafts || {};
    const _act = document.activeElement;
    const _actIsAns = !!(_act && _act.classList && _act.classList.contains("tk-ans"));
    const _actId = _actIsAns ? String(_act.dataset.qid == null ? "" : _act.dataset.qid) : "";
    const _selStart = (_actIsAns && typeof _act.selectionStart === "number") ? _act.selectionStart : null;
    const _selEnd = (_actIsAns && typeof _act.selectionEnd === "number") ? _act.selectionEnd : null;
    box.querySelectorAll("input.tk-ans").forEach((iv) => {
      const qid = String(iv.dataset.qid == null ? "" : iv.dataset.qid);
      if (!qid) return;
      const val = String(iv.value || "");
      if (val) st.tkAnsDrafts[qid] = val; else delete st.tkAnsDrafts[qid];
    });
    box.innerHTML = "";
    // 0.9.19 FIX-2 (P2): счётчик «вопросов / новых» в заголовке блока.
    const _newCnt = items.filter((x) => !((x.status === "answered") || x.answered_at ||
      x.human_response || x.answer)).length;
    const _hdr = document.createElement("div");
    _hdr.className = "tk-q-counter hint";
    _hdr.textContent = "вопросов: " + items.length + " · новых: " + _newCnt;
    box.appendChild(_hdr);
    items.forEach((it) => {
      const row = document.createElement("div");
      row.className = "set-pending-row";
      // 0.9.17 P9b: показываем ответ человека. Схема (schema_v2.sql:64-75):
      // status='answered' + answered_at (значения 'replied' НЕТ), kind='info' —
      // отчёт агента (маппинг 'report'->'info' делает бэкенд, report_tools.py).
      const _kindLbl = { question: "вопрос", info: "отчёт",
        confirm_close: "подтверждение закрытия", permission: "разрешение" };
      const _ans = it.human_response || it.answer || "";
      const _at = it.answered_at || "";
      const _done = (it.status === "answered") || !!_at || !!_ans;
      row.innerHTML = "<strong>задача #" + esc(it.task_id == null ? "-" : it.task_id) +
        "</strong><span class=\"pending-meta\">" + esc(_kindLbl[it.kind] || it.kind || "question") +
        " · " + esc(it.created_at || "") + "</span>" +
        '<div class="tk-q-text">' + esc(it.quest || "") + "</div>" +
        (_done
          ? '<div class="tk-q-answered"><span class="pending-meta">ответ человека' +
            (_at ? " · " + esc(_at) : "") + "</span>" +
            '<div class="tk-q-text">' + esc(_ans || "(пусто)") + "</div></div>"
          : '<input type="text" class="tk-ans" data-qid="' + esc(it.id) +
            '" placeholder="Ваш ответ">' +
            ' <button class="btn-primary tk-answer" type="button">Ответить</button>');
      // 0.9.19 FIX-1: вернуть черновик в поле + не сбрасывать фокус/каретку.
      const _iv0 = row.querySelector(".tk-ans");
      if (_iv0) {
        const _qid0 = String(it.id == null ? "" : it.id);
        if (st.tkAnsDrafts[_qid0]) _iv0.value = st.tkAnsDrafts[_qid0];
        _iv0.addEventListener("input", () => {
          const v = String(_iv0.value || "");
          if (v) st.tkAnsDrafts[_qid0] = v; else delete st.tkAnsDrafts[_qid0];
        });
        if (_actId && _actId === _qid0) {
          try {
            _iv0.focus();
            if (_selStart != null && _selEnd != null) _iv0.setSelectionRange(_selStart, _selEnd);
          } catch (e) { /* фокус — best-effort, не ломаем рендер */ }
        }
      }
      const _ansBtn = row.querySelector(".tk-answer");
      if (_ansBtn) _ansBtn.addEventListener("click", async () => {
        const iv = row.querySelector(".tk-ans");
        const text = iv ? String(iv.value || "").trim() : "";
        if (!text) { tasksHint("введите ответ", true); return; }
        let r;
        try { r = await api().task_answer(it.id, text); }
        catch (e) { tasksHint("task_answer: " + e, true); return; }
        if (!r || !r.ok) { tasksHint((r && r.error) || "не отвечено", true); return; }
        tasksHint("ответ передан агенту");
        delete st.tkAnsDrafts[String(it.id == null ? "" : it.id)];   // 0.9.19 FIX-1
        loadTasksView(true);
      });
      // 0.9.19 FIX-2 (P2): каждый вопрос — <details class="tk-q"> (СВЁРНУТ по
      // умолчанию). summary: #задачи + kind + время + 1 строка текста; внутри —
      // полный текст + input ответа (черновик FIX-1) + кнопка «Ответить».
      const _det = document.createElement("details");
      _det.className = "tk-q";
      _det.dataset.qid = String(it.id == null ? "" : it.id);
      const _sum = document.createElement("summary");
      _sum.innerHTML = "<strong>#" + esc(it.task_id == null ? "-" : it.task_id) + "</strong> " +
        esc(_kindLbl[it.kind] || it.kind || "question") + " · " + esc(it.created_at || "") +
        ' <span class="pending-meta">' + esc(_tkOneLine(it.quest || "")) + "</span>";
      _det.appendChild(_sum);
      _det.appendChild(row);
      box.appendChild(_det);
    });
  }

  // 0.9.14 п.5 (HR 2ad4c479): мини-бейджи ролей участников задачи.
  // t.roles = [{agent, role}] из v_task_board (task_participants, schema_v3).
  const ROLE_ICON = { coordinator: "👑", executor: "🛠", reviewer: "👁", observer: "👀", peer: "👤" };
  const ROLE_LABEL = { coordinator: "координация", executor: "работает", reviewer: "ревью", observer: "наблюдает", peer: "участник" };
  function rolesBadges(roles) {
    let list = [];
    try {
      list = (typeof roles === "string" && roles)
        ? (JSON.parse(roles) || [])
        : (Array.isArray(roles) ? roles : []);
    } catch (e) { list = []; }
    if (!list.length) return "";
    const seen = {};
    const out = list.filter((r) => {
      if (!r || !r.agent || seen[r.agent]) return false;
      seen[r.agent] = true; return true;
    }).map((r) => {
      const role = ROLE_ICON[r.role] ? r.role : "peer";
      return '<span class="tk-role tk-role-' + esc(role) +
        '" title="' + esc(r.agent) + " — " + esc(ROLE_LABEL[role] || r.role) + '" data-role="' +
        esc(role) + '" data-agent="' + esc(r.agent) + '" data-note="' +
        esc(r.note || "") + '>' + ROLE_ICON[role] + " " + esc(r.agent) + "</span>";
    }).join("");
    return out ? ' <span class="tk-roles">' + out + "</span>" : "";
  }
  // 0.9.21 fix6 (D/d4): «кто на задаче» — бейдж N/M + таблица в модалке «текст».
  function _whoNm(t) {
    const M = (t.min_agents != null && Number(t.min_agents) >= 1) ? Number(t.min_agents) : 1;
    const cs = (t.claims && t.claims.length) ? t.claims : [];
    let N = 0;
    for (let i = 0; i < cs.length; i++) { if (cs[i] && cs[i].claimed_at) N++; }
    return { n: N, m: M, cs: cs };
  }
  function whoCell(t) {
    const w = _whoNm(t);
    const running = ["in_progress", "waiting_human", "need_confirm_close"].indexOf(t.status) >= 0;
    const ok = running || w.n >= w.m;
    let tip = "min_agents=" + w.m;
    for (let i = 0; i < w.cs.length; i++) {
      const c = w.cs[i] || {};
      tip += "\n" + (c.agent || "?") + ": прочитал=" + (c.read_at || "-") + ", взял=" + (c.claimed_at || "-");
    }
    return '<span class="tk-badge ' + (ok ? "tk-claims-ok" : "tk-claims-wait") + '" title="' + esc(tip) + '">' +
      w.n + "/" + w.m + "</span>";
  }
  function _whoTime(s) {
    s = String(s || "");
    const m = s.match(/(\d{2}:\d{2}:\d{2})/);
    return m ? m[1] : (s || "—");
  }
  function _whoBlock(t) {
    const cs = (t.claims && t.claims.length)
      ? t.claims.slice().sort(function (a, b) {
          return String(a.read_at || "").localeCompare(String(b.read_at || "")) ||
                 String(a.agent || "").localeCompare(String(b.agent || ""));
        }) : [];
    const w = _whoNm(t);
    let owner = "";
    for (let i = 0; i < cs.length; i++) { if (cs[i] && cs[i].claimed_at && !owner) owner = cs[i].agent; }
    if (!cs.length) {
      return '<div class="tk-ev"><span class="tk-ev-kind">кто</span>' +
        '<span class="tk-ev-body">пометок пока нет (диспетчер ставит их автоматически)</span></div>';
    }
    let rows = "";
    for (let i = 0; i < cs.length; i++) {
      const c = cs[i] || {};
      const read = c.read_at
        ? '<span class="tk-badge tk-claims-read">прочитал</span>'
        : '<span class="tk-badge tk-claims-none">ещё не читал</span>';
      const work = c.claimed_at
        ? '<span class="tk-badge tk-claims-work">работает' + (c.agent === owner ? " (owner)" : "") + "</span>"
        : '<span class="tk-badge tk-claims-none">—</span>';
      rows += "<tr><td>" + esc(c.agent || "?") + "</td><td>" + read + "</td><td>" + work + "</td><td>" +
        _whoTime(c.claimed_at || c.read_at) + "</td></tr>";
    }
    const running = ["in_progress", "waiting_human", "need_confirm_close"].indexOf(t.status) >= 0;
    const ok = running || w.n >= w.m;
    const line = ok
      ? 'Отмечено \u00abвзял\u00bb: <b>' + w.n + " / " + w.m + "</b> — выполняется (min_agents=" + w.m + ")."
      : 'Отмечено \u00abвзял\u00bb: <b>' + w.n + " / " + w.m + "</b> — ещё не запущена (нужно " + (w.m - w.n) + ").";
    return '<div class="tk-ev"><span class="tk-ev-kind">кто на задаче</span>' +
      '<span class="tk-ev-body"><table class="tk-claims-table">' +
      '<thead><tr><th>агент</th><th>прочитал</th><th>взял задачу (работает)</th><th>время</th></tr></thead>' +
      "<tbody>" + rows + "</tbody></table>" +
      '<div class="hint">' + line + '</div></span></div>';
  }

  function renderTaskBoard(rows) {
    const tb = $("tk-board");
    if (!tb) return;
    if (!rows.length) {
      tb.innerHTML = '<tr><td colspan="12" class="hint">очередь пуста</td></tr>';
      return;
    }
    tb.innerHTML = "";
    try {
      rows.forEach((t) => {
      const tr = document.createElement("tr");
      const awaiting = ["waiting_human", "need_confirm_close"].indexOf(t.status) >= 0;
      tr.className = awaiting ? "tk-await" : "";
      const cost = (t.cost_rub ? Number(t.cost_rub).toFixed(2) : "0.00");
      const mins = (t.elapsed_sec ? Math.round(t.elapsed_sec / 60) + " мин" : "—");
      tr.innerHTML =
        "<td>" + esc(t.id) + "</td>" +
        /* 0.9.12 A2 */ '<td class="tk-name" title="' + esc(t.title) +
          (t.prompt ? "\n\nтекст: " + esc(String(t.prompt).slice(0, 400)) : "") +
          (t.result_tail ? "\n\nитог: " + esc(String(t.result_tail).slice(0, 400)) : "") +
          '">' + esc(t.title) +
          (t.result_tail ? '<div class="hint">' + esc(String(t.result_tail).slice(0, 80)) +
           (String(t.result_tail).length > 80 ? "…" : "") + "</div>" : "") + "</td>" +
        "<td>" + esc(t.level) + "</td>" +
        '<td><span class="tk-badge tk-' + esc(t.status) + '">' +
          esc(TASK_STATUS_LABEL[t.status] || t.status) + "</span>" +
          /* 0.9.14 п.5 (HR 2ad4c479): кто работает/ревью/координация (task_participants) */
          rolesBadges(t.roles) + "</td>" +
        // 0.9.21 fix6 (D/d4): колонка «кто» (N/min_agents) — мокап 0cefb3cc
        "<td>" + whoCell(t) + "</td>" +
        "<td>" + esc(t.priority) + "</td>" +
        '<td title="токены: ' + esc(t.tokens_used || 0) + '">' +
        esc(t.steps_used || 0) + "</td>" +
        "<td>" + esc(t.n_questions || 0) + "</td>" +
        "<td>" + esc(cost) + "</td>" +
        "<td>" + esc(mins) + "</td>" +
        "<td>" + esc(t.scheduled_at || "—") + "</td>" +
        '<td class="tk-actions"></td>';
      const act = tr.querySelector(".tk-actions");
      const mk = (label, cls, fn, title) => {
        const b = document.createElement("button");
        b.type = "button"; b.className = cls; b.textContent = label;
        if (title) b.title = title;
        b.addEventListener("click", () => fn(t, b));
        act.appendChild(b);
      };
      // 0.9.16 P3: две кнопки — базовая история / расширенная (tool-вызовы)
      mk("история", "btn-ghost", (x) => showTaskHistory(x.id, "base"),
         "базовая: сообщения user/assistant и отчёт");
      mk("расшир.", "btn-ghost", (x) => showTaskHistory(x.id, "full"),
         "расширенная: tool-вызовы и все действия");
      /* 0.9.12 A2 */ mk("текст", "btn-ghost", (x) => showTaskText(x),
                        "полный текст задачи и итог");
      mk("вопрос", "btn-ghost", (x, btn) => askTask(x, btn), "спросить человека (задача ждёт ответа)");
      // 0.9.14 п.2 (HR 2ad4c479): «доп.» — вопрос/дополнение к ДЕЙСТВУЮЩЕЙ задаче
      // (падает в сессию работающего агента, без создания новой задачи).
      if (["in_progress", "waiting_human", "need_confirm_close"].indexOf(t.status) >= 0) {
        mk("доп.", "btn-secondary", (x, btn) => injectTask(x, btn),
           "дополнение к действующей задаче (попадёт в сессию работающего агента)");
      }
      // 0.9.1 (HR 2deffcc6): пауза/возобновление задачи
      if (t.status === "paused") {
        mk("▶ Возобновить", "btn-secondary", (x2) => taskPauseToggle(x2, false), "вернуть задачу в работу");
      } else if (t.status === "new" || t.status === "wait") {
        mk("⏸ Пауза", "btn-ghost", (x2) => taskPauseToggle(x2, true), "поставить задачу на паузу: не берётся диспетчером");
      }
      mk("Закрыть ✓", "btn-primary", (x) => closeTask(x, true), "подтвердить выполнение: status=done");
      mk("Отклонить ✗", "btn-secondary", (x) => closeTask(x, false), "вернуть в работу: status=in_progress");
      tb.appendChild(tr);
      });
    } catch (err) {
      const errTr = document.createElement('tr');
      const errTd = document.createElement('td');
      errTd.colSpan = 12; errTd.className = 'hint';
      errTd.textContent = 'ОШИБКА РЕНДЕРА ДОСКИ: ' + (err && err.message ? err.message : '');
      errTr.appendChild(errTd);
      tb.appendChild(errTr);
      if (window.console && console.error) console.error("renderTaskBoard:", err);
    }
  }

  function showTaskText(t) {
    // 0.9.12 A2 (22ab0636): модалка полного текста задачи (prompt) + result_tail.
    const box = $("tk-history");
    if (!box) return;
    box.classList.remove("hidden");
    box.innerHTML = "<h4>задача #" + esc(t.id) + " — " + esc(t.title || "") + "</h4>" +
      '<div class="tk-ev"><span class="tk-ev-kind">текст</span>' +
      '<span class="tk-ev-body">' + esc(String(t.prompt == null ? "(нет prompt в вьюхе)" : t.prompt)) +
      "</span></div>" +
      '<div class="tk-ev"><span class="tk-ev-kind">сводка</span>' +
      '<span class="tk-ev-body">' + esc(String(t.summary || t.result_tail || "(пусто)")) +
      "</span></div>" +
      // 0.9.16 P4: файл отчёта + раскрывающийся полный отчёт
      (t.report_path
        ? '<div class="tk-ev"><span class="tk-ev-kind">отчёт</span>' +
          '<span class="tk-ev-body">файл: ' + esc(t.report_path) + "</span></div>" : "") +
      '<details class="tk-report"><summary>Полный отчёт</summary><pre>' +
      esc(String(t.report_md || t.result_tail || "(отчёт не сохранён)")) + "</pre></details>" +
      // 0.9.21 fix6 (D/d4): блок «кто на задаче» (claims) — мокап 0cefb3cc
      _whoBlock(t);
  }

  async function showTaskHistory(id, mode) {
    // 0.9.16 P3: mode = 'base' (user/assistant + отчёты) | 'full' (всё)
    mode = mode || "base";
    const box = $("tk-history");
    if (!box) return;
    let r;
    // 0.9.16 P3: переключение базовая/расширенная БЕЗ повторного запроса (cache)
    if (st.taskHistory && st.taskHistory.id === id && st.taskHistory.r && st.taskHistory.r.ok) {
      r = st.taskHistory.r;
    } else {
      try { r = await api().task_history(id, 100); }
      catch (e) { box.classList.remove("hidden"); box.textContent = "task_history: " + e; return; }
    }
    box.classList.remove("hidden");
    if (!r || !r.ok) { box.textContent = "ошибка: " + ((r && r.error) || "?"); return; }
    /* 0.9.12 A3 */ const msgs = r.messages || [];
    /* 0.9.12 A3 */ const tev = r.tool_events || [];
    const items = r.items || [];
    // 0.9.16 P3: базовый фильтр — только user/assistant и события-отчёты
    const _base = msgs.filter((m) => m.role === "user" || m.role === "assistant");
    const _baseItems = items.filter((it) => ["report", "result", "task_result"].indexOf(it.kind) >= 0);
    if (!msgs.length && !tev.length && !items.length) { box.textContent = "событий нет"; return; }
    const _evHtml = items.map((it) => {
      let p = it.payload;
      if (p && typeof p === "object") p = JSON.stringify(p);
      return '<div class="tk-ev"><span class="tk-ev-kind">' + esc(it.kind) + "</span>" +
        '<span class="tk-ev-ts">' + esc(it.ts || "") + "</span>" +
        '<span class="tk-ev-body">' + esc(p == null ? "" : String(p)) + "</span></div>";
    }).join("");
    // 0.9.12 A3: user/assistant сообщения — как в вкладке «Чат», а не JSON.
    // 0.9.16 P3: base — только user/assistant; full — все сообщения.
    const _msgHtml = (mode === "full" ? msgs : _base).map((m) =>
      '<div class="tk-ev tk-msg-' + esc(m.role || "") + '">' +
        '<span class="tk-ev-kind">' + esc(m.role || "") + "</span>" +
        '<span class="tk-ev-ts">' + esc(m.created_at || "") + "</span>" +
        '<span class="tk-ev-body">' + esc(String(m.content == null ? "" : m.content)) +
        "</span></div>").join("");
    // 0.9.12 A3: tool-карточки ок/ошибка.
    const _toolHtml = tev.map((t) => {
      const st8 = (t.ok === null || typeof t.ok === "undefined") ? "?" : (t.ok ? "ok" : "fail");
      return '<div class="tk-ev tk-tool-' + st8 + '">' +
        '<span class="tk-ev-kind">' + esc(t.name || "") + " [" + st8 + "]</span>" +
        '<span class="tk-ev-ts">' + esc(t.ts || "") + "</span>" +
        '<span class="tk-ev-body">' + esc(String(t.result == null ? "" : t.result)) +
        "</span></div>";
    }).join("");
    // 0.9.16 P3: tool-карточки и события — только в режиме full; base: отчёты
    const _toolHtmlFull = (mode === "full") ? _toolHtml : "";
    const _evHtmlShow = (mode === "full") ? _evHtml :
      _baseItems.map((it) => {
        let p = it.payload;
        if (p && typeof p === "object") p = JSON.stringify(p);
        return '<div class="tk-ev"><span class="tk-ev-kind">' + esc(it.kind) + "</span>" +
          '<span class="tk-ev-ts">' + esc(it.ts || "") + "</span>" +
          '<span class="tk-ev-body">' + esc(p == null ? "" : String(p)) + "</span></div>";
      }).join("");
    // 0.9.14 п.3: кнопка «Свернуть» — история закрывается без перезагрузки вкладки
    box.innerHTML =
      '<span class="tk-hist-head"><b>история задачи #' + esc(id) + "</b></span>" +
      // 0.9.16 P8: экспорт истории задачи в .md (бэкенд task_export + диалог)
      '<button class="btn-ghost tk-hist-save" id="tk-hist-save-btn" type="button">💾 Сохранить задачу</button>' +
      '<button class="btn-ghost tk-hist-close" id="tk-hist-close-btn" type="button">✕ Свернуть</button>' +
      ((_msgHtml || _toolHtmlFull) ? '<div class="tk-feed">' + _msgHtml + _toolHtmlFull + "</div>" : "") +
      _evHtmlShow;
    // 0.9.16 P3: кэш для переключения без повторного запроса + вкладки active
    st.taskHistory = { id: id, mode: mode, r: r };
    document.querySelectorAll(".tk-hist-tab").forEach((tb) => {
      tb.classList.toggle("active", tb.getAttribute("data-mode") === mode);
    });
    // 0.9.16 P3: привязка вкладок — ОДИН РАЗ (без утечки слушателей)
    if (!window.__hiveHistTabsBound) {
      window.__hiveHistTabsBound = true;
      document.querySelectorAll(".tk-hist-tab").forEach((tb) => {
        tb.addEventListener("click", () => {
          if (st.taskHistory && st.taskHistory.id)
            showTaskHistory(st.taskHistory.id, tb.getAttribute("data-mode"));
        });
      });
    }
    // 0.9.16 P8: обработчик «💾 Сохранить задачу»
    const _sv = $("tk-hist-save-btn");
    if (_sv) _sv.addEventListener("click", async function () {
      _sv.disabled = true;
      let r2;
      try { r2 = await api().task_export(id, "md"); }
      catch (e) { tasksHint("task_export: " + e, true); _sv.disabled = false; return; }
      _sv.disabled = false;
      if (!r2 || !r2.ok) { tasksHint("экспорт: " + ((r2 && r2.error) || "?"), true); return; }
      tasksHint(r2.saved ? "задача сохранена: " + r2.saved : "отмена");
    });
    const _cl = $("tk-hist-close-btn");
    if (_cl) _cl.addEventListener("click", function () {
      box.classList.add("hidden");
      box.innerHTML = "";
    });
  }

  async function closeTask(t, ok) {
    const note = ok ? "подтверждено в UI" : "отклонено в UI — вернуть в работу";
    let r;
    try { r = await api().task_close(t.id, ok, note); }
    catch (e) { tasksHint("task_close: " + e, true); return; }
    if (!r || !r.ok) { tasksHint((r && r.error) || "не закрыто", true); return; }
    tasksHint("задача #" + t.id + " -> " + (r.status === "done" ? "закрыта" : "вернута в работу"));
    loadTasksView(true);
  }

  async function askTask(t, btn) {
    const q = window.prompt("Вопрос человеку по задаче #" + t.id + ":", "Нужно уточнение:");
    if (q == null || !String(q).trim()) return;
    let r;
    try { r = await api().task_ask(t.id, String(q).trim()); }
    catch (e) { tasksHint("task_ask: " + e, true); return; }
    if (!r || !r.ok) { tasksHint((r && r.error) || "не отправлено", true); return; }
    tasksHint("вопрос задан (request #" + r.request_id + ")");
    loadTasksView(true);
  }
  // 0.9.14 п.2 (HR 2ad4c479): дополнение к действующей задаче.
  async function injectTask(t, btn) {
    const q = window.prompt("Дополнение к действующей задаче #" + t.id + " (агент учтёт его на следующем шаге):", "");
    if (q == null || !String(q).trim()) return;
    let r;
    try { r = await api().task_inject(t.id, String(q).trim()); }
    catch (e) { tasksHint("task_inject: " + e, true); return; }
    if (!r || !r.ok) {
      const why = (r && (r.reason === "no_session" || r.reason === "no_task"))
        ? " (задача не запущена — сессии нет)" : "";
      tasksHint("не отправлено: " + ((r && (r.error || r.reason)) || "?") + why, true);
      return;
    }
    tasksHint("дополнение отправлено (msg #" + r.msg_id + ") — агент учтёт его на следующем шаге");
    loadTasksView(true);
  }
  /* ---------------- 0.6.1 (079a96cf R1-R3): РЕЖИМ РАБОТЫ ---------------- */
  function modeFillModels(sel, list, keep) {
    if (!sel) return;
    const cur = keep || sel.value || "";
    sel.innerHTML = "";
    const o0 = document.createElement("option");
    o0.value = ""; o0.textContent = "— как у агента";
    sel.appendChild(o0);
    // 0.8.1 (R4, HR 1fe4d90e): метки моделей [vision]/[embedding] — как в
    // «Модели» чата (modelKindLabel), чтобы в слотах не выбирать не-чатные.
    const mtags = ((((st.settingsView || {}).models) || {}).tags) || {};
    (list || []).forEach((m) => {
      const id = typeof m === "string" ? m : (m.id || m.name || "");
      if (!id) return;
      const o = document.createElement("option");
      o.value = id;
      const tg = mtags[id] || [];
      o.textContent = id + (tg.length ? " [" + tg.join("/") + "]" : modelKindLabel(id));
      sel.appendChild(o);
    });
    if (cur) sel.value = cur;
    if (sel.value !== cur) sel.value = "";
  }

  /* ================= 0.9.20: МУЛЬТИАГЕНТНОСТЬ (переупаковка) =================
     agents[] — до 5 слотов основных агентов (имя, модель, контекст%, рестарт%, enabled);
     max_parallel основных = число включённых агентов (1..5).
     extra_team — «дополнительная команда» (3..5: coordinator<=1, reviewer>=1, executor<=3).
     workers_enabled — гейт воркеров (дефолт false): блок воркеров скрыт, код НЕ удалён. */
  var H0920_SLOT_NAMES = ["alfa", "bravo", "gemma", "charlie", "foxtrot"];  // 0.9.20 fix5 (HR a96d2fc3): стандартный набор
  var H0920_SLOT_MAX = 5;
  var H0920_ET_ROLES = ["coordinator", "reviewer", "executor"];

  function h0920Show(id, on) {
    var el = $(id);
    if (!el) return;
    el.classList.toggle("hidden", !on);
    el.style.display = on ? "" : "none";
    var lab = (el.closest ? el.closest("label") : null);
    if (lab && lab !== el) {
      lab.classList.toggle("hidden", !on);
      lab.style.display = on ? "" : "none";
    }
  }

  function h0920SlotDefaults(i) {
    return { name: H0920_SLOT_NAMES[i] || ("agent" + (i + 1)),
             model: "",
             context_usage_percent: 95,
             controlled_restart_threshold: 80,
             completion_max_tokens: 1000000,
             min_tool_calls_for_controlled_restart: 3,
             enabled: i === 0 };
  }

  function h0920SlotModelOptions(sel, models, cur) {
    if (!sel) return;
    sel.innerHTML = "";
    var o0 = document.createElement("option");
    o0.value = ""; o0.textContent = "— как у агента";
    sel.appendChild(o0);
    (models || []).forEach(function (m) {
      var id = (typeof m === "string") ? m : ((m && (m.id || m.name)) || "");
      if (!id) return;
      var o = document.createElement("option");
      o.value = id; o.textContent = id;
      sel.appendChild(o);
    });
    if (cur) sel.value = cur;
    if (sel.value !== cur) sel.value = "";
  }

  function h0920RenderAgents(list) {
    var body = $("agent-slots-body");
    if (!body) return;
    var models = st.modelsList || st.models || [];
    var arr = (list && list.length) ? list.slice() : [h0920SlotDefaults(0)];  // 0.9.21 fix6: min 1 агент, не 5 сразу
    if (arr.length > H0920_SLOT_MAX) arr = arr.slice(0, H0920_SLOT_MAX);
    body.innerHTML = "";
    for (var i = 0; i < arr.length; i++) {
      var d = h0920SlotDefaults(i);
      var a = arr[i] || {};
      var tr = document.createElement("tr");
      tr.setAttribute("data-slot", String(i));
      var tdN = document.createElement("td");
      var inN = document.createElement("input");
      inN.type = "text"; inN.maxLength = 24; inN.className = "slot-name";
      inN.value = (a.name != null ? String(a.name) : d.name);
      tdN.appendChild(inN); tr.appendChild(tdN);
      var tdM = document.createElement("td");
      var selM = document.createElement("select");
      selM.className = "slot-model mode-model";
      h0920SlotModelOptions(selM, models, a.model || "");
      tdM.appendChild(selM); tr.appendChild(tdM);
      var tdC = document.createElement("td");
      var inC = document.createElement("input");
      inC.type = "number"; inC.min = "50"; inC.max = "100"; inC.className = "slot-ctx";
      inC.value = String(a.context_usage_percent != null
        ? a.context_usage_percent : d.context_usage_percent);
      tdC.appendChild(inC); tr.appendChild(tdC);
      var tdR = document.createElement("td");
      var inR = document.createElement("input");
      inR.type = "number"; inR.min = "50"; inR.max = "100"; inR.className = "slot-restart";
      inR.value = String(a.controlled_restart_threshold != null
        ? a.controlled_restart_threshold : d.controlled_restart_threshold);
      tdR.appendChild(inR); tr.appendChild(tdR);
      // 0.9.20 fix5: max_tokens + min_tool_calls (те же поля, что в БД основных агентов)
      var tdT = document.createElement("td");
      var inT = document.createElement("input");
      inT.type = "number"; inT.min = "256"; inT.max = "1000000"; inT.className = "slot-mtok";
      inT.value = String(a.completion_max_tokens != null
        ? a.completion_max_tokens : d.completion_max_tokens);
      tdT.appendChild(inT); tr.appendChild(tdT);
      var tdU = document.createElement("td");
      var inU = document.createElement("input");
      inU.type = "number"; inU.min = "1"; inU.max = "50"; inU.className = "slot-mtcalls";
      inU.value = String(a.min_tool_calls_for_controlled_restart != null
        ? a.min_tool_calls_for_controlled_restart : d.min_tool_calls_for_controlled_restart);
      tdU.appendChild(inU); tr.appendChild(tdU);
      var tdE = document.createElement("td");
      var inE = document.createElement("input");
      inE.type = "checkbox"; inE.className = "slot-enabled";
      inE.checked = (a.enabled != null) ? !!a.enabled : d.enabled;
      tdE.appendChild(inE); tr.appendChild(tdE);
      body.appendChild(tr);
    }
    var sc = $("agent-slots-count");
    if (sc) sc.textContent = "агентов: " + arr.length + " из 5 (в этой версии ПО максимум 5)";
    var h = $("agent-slots-hint");
    if (h) h.textContent = "0.9.21 fix6: +/− агент (1..5); max контекст + % авто-рестарта у каждого агента; max_tokens/min_tool_calls — те же поля, что в БД агентов";
    h0920BindSlotButtons();
  }
  var H0920_SLOT_BTN_BOUND = false;
  function h0920BindSlotButtons() {
    if (H0920_SLOT_BTN_BOUND) return;
    var add = $("agent-slots-add");
    var rem = $("agent-slots-remove");
    if (add) add.onclick = h0920AddAgent;
    if (rem) rem.onclick = h0920RemoveAgent;
    H0920_SLOT_BTN_BOUND = true;
  }
  function h0920AddAgent() {
    var cur = h0920CollectAgents();
    if (cur.length >= H0920_SLOT_MAX) { alert("Максимум 5 агентов в этой версии ПО"); return; }
    cur.push(h0920SlotDefaults(cur.length));
    h0920RenderAgents(cur);
  }
  function h0920RemoveAgent() {
    var cur = h0920CollectAgents();
    if (cur.length <= 1) { alert("Минимум 1 агент"); return; }
    cur.pop();
    h0920RenderAgents(cur);
  }

  function h0920CollectAgents() {
    var body = $("agent-slots-body");
    var out = [];
    if (!body) return out;
    var rows = body.querySelectorAll("tr");
    for (var i = 0; i < rows.length && out.length < H0920_SLOT_MAX; i++) {
      var tr = rows[i];
      var nEl = tr.querySelector(".slot-name");
      var mEl = tr.querySelector(".slot-model");
      var cEl = tr.querySelector(".slot-ctx");
      var rEl = tr.querySelector(".slot-restart");
      var eEl = tr.querySelector(".slot-enabled");
      var name = ((nEl && nEl.value) || "").trim() || H0920_SLOT_NAMES[i] || ("agent" + (i + 1));
      var ctx = parseInt((cEl && cEl.value) || "95", 10);
      var rst = parseInt((rEl && rEl.value) || "80", 10);
      // 0.9.20 fix5: max_tokens (256..1000000) + min_tool_calls (1..50)
      var tEl = tr.querySelector(".slot-mtok");
      var uEl = tr.querySelector(".slot-mtcalls");
      var mtok = parseInt((tEl && tEl.value) || "1000000", 10);
      var mtcalls = parseInt((uEl && uEl.value) || "3", 10);
      if (isNaN(ctx)) ctx = 95;
      if (isNaN(rst)) rst = 80;
      if (isNaN(mtok)) mtok = 1000000;
      if (isNaN(mtcalls)) mtcalls = 3;
      ctx = Math.min(100, Math.max(50, ctx));
      rst = Math.min(100, Math.max(50, rst));
      mtok = Math.min(1000000, Math.max(256, mtok));
      mtcalls = Math.min(50, Math.max(1, mtcalls));
      out.push({ name: name,
                 model: ((mEl && mEl.value) || ""),
                 context_usage_percent: ctx,
                 controlled_restart_threshold: rst,
                 completion_max_tokens: mtok,
                 min_tool_calls_for_controlled_restart: mtcalls,
                 enabled: !!(eEl && eEl.checked) });
    }
    return out;
  }

  function h0920RenderExtraTeam(et) {
    var en = $("agent-extra-team-enabled");
    var cnt = $("agent-extra-team-count");
    var body = $("agent-extra-team-body");
    if (!body) return;
    var e = et || {};
    var members = (e.members && e.members.length) ? e.members : [];
    if (en) en.checked = !!e.enabled;
    var n = (members && members.length) ? members.length : 0;  // 0.9.21 fix6: 0..5 по кнопке (без min 3)
    if (n > 5) n = 5;
    if (cnt) cnt.value = String(n);
    var models = st.modelsList || st.models || [];
    body.innerHTML = "";
    for (var i = 0; i < n; i++) {
      var m = members[i] || {};
      var role = m.role || (i === 0 ? "coordinator" : "executor");  // 0.9.20 fix5: свободное назначение ролей
      var tr = document.createElement("tr");
      var tdN = document.createElement("td");
      var inN = document.createElement("input");
      inN.type = "text"; inN.maxLength = 24; inN.className = "et-name";
      inN.value = (m.name != null ? String(m.name) : ("extra" + (i + 1)));
      tdN.appendChild(inN); tr.appendChild(tdN);
      var tdR = document.createElement("td");
      var selR = document.createElement("select");
      selR.className = "et-role";
      H0920_ET_ROLES.forEach(function (r) {
        var o = document.createElement("option");
        o.value = r; o.textContent = r;
        selR.appendChild(o);
      });
      selR.value = role;
      tdR.appendChild(selR); tr.appendChild(tdR);
      var tdM = document.createElement("td");
      var selM = document.createElement("select");
      selM.className = "et-model mode-model";
      h0920SlotModelOptions(selM, models, m.model || "");
      tdM.appendChild(selM); tr.appendChild(tdM);
      // 0.9.21 fix6: max контекст (токены) + авто-рестарт % у каждого extra-агента (longlive)
      var tdT = document.createElement("td");
      var inT = document.createElement("input");
      inT.type = "number"; inT.min = "256"; inT.max = "1000000"; inT.className = "et-mtok";
      inT.value = String(m.completion_max_tokens != null ? m.completion_max_tokens : 1000000);
      tdT.appendChild(inT); tr.appendChild(tdT);
      var tdR = document.createElement("td");
      var inR = document.createElement("input");
      inR.type = "number"; inR.min = "50"; inR.max = "100"; inR.className = "et-restart";
      inR.value = String(m.controlled_restart_threshold != null ? m.controlled_restart_threshold : 95);
      tdR.appendChild(inR); tr.appendChild(tdR);
      body.appendChild(tr);
    }
    h0920ApplyExtraTeamVis();
  }

  function h0920CollectExtraTeam() {
    var en = $("agent-extra-team-enabled");
    var body = $("agent-extra-team-body");
    var members = [];
    if (body) {
      var rows = body.querySelectorAll("tr");
      for (var i = 0; i < rows.length && members.length < 5; i++) {
        var tr = rows[i];
        var nEl = tr.querySelector(".et-name");
        var rEl = tr.querySelector(".et-role");
        var mEl = tr.querySelector(".et-model");
        var etT = tr.querySelector(".et-mtok");
        var etR = tr.querySelector(".et-restart");
        var etMtok = parseInt((etT && etT.value) || "1000000", 10);
        var etRst = parseInt((etR && etR.value) || "95", 10);
        if (isNaN(etMtok)) etMtok = 1000000;
        if (isNaN(etRst)) etRst = 95;
        etMtok = Math.min(1000000, Math.max(256, etMtok));
        etRst = Math.min(100, Math.max(50, etRst));
        members.push({ name: ((nEl && nEl.value) || "").trim() || ("extra" + (i + 1)),
                       role: ((rEl && rEl.value) || "executor"),
                       model: ((mEl && mEl.value) || ""),
                       completion_max_tokens: etMtok,
                       controlled_restart_threshold: etRst });
      }
    }
    return { enabled: !!(en && en.checked), members: members };
  }

  function h0920ApplyExtraTeamVis() {
    var en = $("agent-extra-team-enabled");
    var on = !!(en && en.checked);
    h0920Show("agent-extra-team-table", on);
    h0920Show("agent-extra-team-count", on);
    var h = $("agent-extra-team-hint");
    if (h) h.textContent = on
      ? "0.9.20 fix5: СВОБОДНОЕ назначение ролей (coordinator/reviewer/executor), лимит = 5 агентов (БД sqlite)"
      : "доп. команда выключена (опция; 3..5 агентов)";
  }

  function h0920ApplyWorkersGate(on) {
    st.workersEnabled = !!on;
    var hid = $("agent-workers-enabled");
    if (hid) hid.value = st.workersEnabled ? "1" : "0";
    h0920Show("agent-workers", st.workersEnabled);
    h0920Show("agent-workers-count", st.workersEnabled);
    h0920Show("agent-workers-mode", st.workersEnabled);
    h0920Show("agent-m-worker", st.workersEnabled);
    h0920Show("tk-workers-block", st.workersEnabled);
  }

  function collectModeOpts() {
    const lvl = val("agent-level-mode") || "basic";
    const models = {};
    const m = val("agent-m-agent");
    if (m) models.agent = m;
    if (lvl !== "basic") {
      const b = val("agent-m-agent-b");
      if (b) models.agent_b = b;
      if (lvl === "high") {
        const c = val("agent-m-coordinator");
        if (c) models.coordinator = c;
      }
    }
    // 0.9.8 S4 (0b330c39): модель воркеров — на всех уровнях (не только
    // high): собираем при включённых воркерах, как только человек выбрал.
    const _wEl = $("agent-workers");
    const _wOn = !!(_wEl && _wEl.checked);
    if (_wOn) {
      const w = val("agent-m-worker");
      if (w) models.worker = w;
    }
    const workers = {
      enabled: !!$("agent-workers") && $("agent-workers").checked,
      count: parseInt(val("agent-workers-count"), 10) || 0,
      mode: val("agent-workers-mode") || "parallel",
    };
    // 0.9.4: basic/mid тоже могут держать воркеров (0/2/4) — саб-исполнители
    // с finish-логикой (SOW HR 1ffb7aa0). Форс-офф basic убран.
    // 0.8.1 (R5, HR 1fe4d90e): role из level_opts убран (конфликт с логикой
    // serial/peer2peer); распределение ролей живёт в «Логике работы агентов»
    const opts = { models: models, workers: workers,
                   logic: "longlive" };
    // KG_S6_SUBTEAM (0.8.5): high + доп-команда => sub_team/sub_team_size, воркеры off
    if (lvl === "high" && $("agent-subteam") && $("agent-subteam").checked) {
      opts.sub_team = true;
      opts.sub_team_size = (parseInt(val("agent-subteam-size"), 10) === 5) ? 5 : 3;
      // 0.9.1 (HR 2deffcc6): режим команды параллельно/последовательно + модели копией
      const sm = $("agent-subteam-mode");
      opts.sub_team_mode = sm ? (sm.value || "parallel") : "parallel";
      opts.sub_team_models = Object.assign({}, models);  // копия моделей основных агентов
      opts.workers.enabled = false; opts.workers.count = 0;
    }
    // 0.9.6 (d7152571 P0-H2, W3C-096): доп-рой extra_team (третья БД extra.sqlite).
    // XOR с sub_team: нормализатор kg_level_opts тоже применяет XOR, здесь —
    // для мгновенного отклика UI (снять галочку у соперника).
    const exBoxEl = $("agent-extra");
    if (lvl === "high" && exBoxEl && exBoxEl.checked) {
      opts.extra_team = { enabled: true,
                          size: (parseInt(val("agent-extra-size"), 10) === 5) ? 5 : 3 };
      if (opts.sub_team) { opts.sub_team = false; opts.sub_team_size = 3; }
    }
    // 0.9.20: мультиагентность — слоты агентов, доп. команда, гейт воркеров
    opts.agents = h0920CollectAgents();
    opts.extra_team = h0920CollectExtraTeam();
    opts.workers_enabled = (($("agent-workers-enabled") || {}).value === "1");
    const py = val("agent-prompts-yaml");
    if (py) opts.prompts_yaml = py;
    // 0.9.17 P4: ручное имя агента (пусто = по умолчанию alfa/bravo/charlie)
    const cn = (val("agent-custom-name") || "").trim();
    if (cn) opts.custom_names = { agent: cn };
    return opts;
  }

  async function loadModeBlock() {
    const adv = $("agent-mode-adv");
    if (!adv) return;
    let models = st.modelsList || st.models || [];  // 0.8.2 r219: единый кэш (был рассинхрон со st.models)
    if (!models.length) {
      try {
        const r = await api().agent_models();
        if (r && r.ok) {
          models = r.models || [];
          st.modelsList = models;
          st.models = models;  // 0.8.2 r219: синхронизация кэшей
          if (r.default && !agentModelValue()) st.modelSel = r.default;
        }
      } catch (e) { /* tolerant */ }
    }
    // 0.8.2 (r219b): r2 объявлялась внутри try{} и ИСПОЛЬЗОВАЛАСЬ после блока ->
    // ReferenceError: r2 is not defined -> весь loadModeBlock падал при КАЖДОЙ
    // загрузке -> 4 селекта моделей (agent-m-*) оставались ПУСТЫМИ
    // («по прежнему не дает выбрать модели для работы агента», HR 98bb6260).
    let cur = {}, r2ok = null;
    try {
      const r2 = await api().agent_settings_get();
      if (r2 && r2.ok) { cur = r2.level_opts || {}; r2ok = r2; }
    } catch (e2) { /* tolerant */ }
    const curM = (cur.models || {});
//0.7.1(HR85a31beb N4): восстанавливаем УРОВЕНЬ/ЛОГИКУ/РОЛЬ из сохранённого режима.
// Раньше после перезагрузки селектор всегда показывал basic: level_opts
// (модели/воркеры) применялись, а сам level на форму не возвращался.
    // 0.8.2 (r219b): level — из ВЕРХНЕГО уровня ответа (r2ok.level);
    // logic — из level_opts.logic. Восстановление под try (не убивает блок).
    try {
      if ($("agent-level-mode")) $("agent-level-mode").value =
        ((r2ok && r2ok.level) || "basic");
      // 0.9.0: выбор логики удалён (GO e4cb84dd): main/доп-команда = longlive, воркеры = finish_task
    } catch (eL) { /* tolerant */ }
    // 0.8.1 (R5): роль из level_opts больше не восстанавливается (удалена)
    modeFillModels($("agent-m-agent"), models, curM.agent || "");
    modeFillModels($("agent-m-agent-b"), models, curM.agent_b || "");
    modeFillModels($("agent-m-coordinator"), models, curM.coordinator || "");
    modeFillModels($("agent-m-worker"), models, curM.worker || "");
    // 0.9.1 (HR 2deffcc6): фиксация «доп-команда копирует модели основных агентов»
    const smn = $("agent-subteam-models-note");
    if (smn) {
      const mm = [];
      if (curM.agent) mm.push("agent=" + curM.agent);
      if (curM.agent_b) mm.push("проверка=" + curM.agent_b);
      if (curM.coordinator) mm.push("коорд.=" + curM.coordinator);
      if (curM.worker) mm.push("воркеры=" + curM.worker);
      smn.textContent = mm.length
        ? "доп-команда копирует модели основных агентов: " + mm.join("; ")
        : "доп-команда скопирует модели основных агентов (задайте их выше)";
    }
    // 0.9.7.1 R4 (d7152571, HR 0134cbcb): доп-рой тоже копирует модели —
    // по РОЛЯМ из основной модели (жёстко прибитых моделей нет);
    // одна и та же модель на разных ролях разрешена.
    const exn = $("agent-extra-note");
    if (exn) {
      const em = [];
      if (curM.agent) em.push("исполнитель=" + curM.agent);
      if (curM.agent_b) em.push("проверка=" + curM.agent_b);
      if (curM.coordinator) em.push("координатор=" + curM.coordinator);
      let etxt = "доп-рой копирует модели ролей основной модели";
      if (em.length) etxt += ": " + em.join("; ");
      etxt += "; допускается одна и та же модель на разных ролях";
      etxt += "; жёстко прибитых моделей нет";
      exn.textContent = etxt;
    }
    const st0 = cur.workers || {};
    if ($("agent-workers")) $("agent-workers").checked = !!st0.enabled;
    if ($("agent-workers-count")) $("agent-workers-count").value =
      String(st0.count || 0);
    if ($("agent-workers-mode")) $("agent-workers-mode").value =
      st0.mode || "parallel";
    // KG_S6_SUBTEAM: восстановление доп-команды из level_opts
    if ($("agent-subteam")) $("agent-subteam").checked = !!cur.sub_team;
    // 0.9.6 W3C-096: восстановление доп-роя из level_opts (после XOR-нормализации:
    // sub_team=on -> extra_team в нормализованном виде уже off)
    try {
      const ext = cur.extra_team || {};
      if ($("agent-extra")) $("agent-extra").checked = !!ext.enabled;
      if ($("agent-extra-size")) $("agent-extra-size").value = String(ext.size === 5 ? 5 : 3);
    } catch (eEx) { /* tolerant */ }
    if ($("agent-subteam-size")) $("agent-subteam-size").value =
      String(cur.sub_team_size === 5 ? 5 : 3);
    if ($("agent-subteam-mode")) $("agent-subteam-mode").value =
      cur.sub_team_mode === "sequential" ? "sequential" : "parallel";
    const py = ((r2ok && r2ok.prompts_yaml) || cur.prompts_yaml || "");  // 0.8.2 r219c: top-level
    try {
      const r3 = await api().agent_prompts_yaml_list();
      const sel = $("agent-prompts-yaml");
      if (sel && r3 && r3.ok) {
        sel.innerHTML = '<option value="">— нет (по задаче)</option>';
        (r3.profiles || []).forEach((p) => {
          const o = document.createElement("option");
          o.value = p.name;
          o.textContent = p.name + (p.level ? " [" + p.level + "]" : "");
          sel.appendChild(o);
        });
        if (py) sel.value = py;
      }
    } catch (e3) { /* tolerant */ }
    // 0.9.20: таблица 5 слотов агентов + доп. команда + гейт воркеров
    try { h0920RenderAgents((r2ok && r2ok.agents) || cur.agents || []); } catch (eA) { /* tolerant */ }
    try { h0920RenderExtraTeam((r2ok && r2ok.extra_team) || cur.extra_team || null); } catch (eE) { /* tolerant */ }
    try { h0920ApplyWorkersGate(!!((r2ok && r2ok.workers_enabled) || cur.workers_enabled)); } catch (eW) { /* tolerant */ }
    applyModeVisibility(val("agent-level-mode") || "basic");
    modeHint("");
  }

  function applyModeVisibility(lvl) {
    // 0.9.1 (HR 2deffcc6, P0): каждый select лежит в СВОЁМ label(.mode-cell) —
    // hidем ТОЛЬКО свою ячейку. Раньше sibling-структура делала closest("label")=null
    // -> row=общий div.agent-row -> при basic/mid скрывался ВЕСЬ ряд моделей
    // («выбор моделей у базового/среднего уровня отсутствует»).
    const mid = lvl === "mid" || lvl === "high";
    const high = lvl === "high";
    const show = (id, on) => {
      const el = $(id);
      if (!el) return;
      const cell = el.closest("label") || el.parentElement;
      if (cell) cell.classList.toggle("hidden", !on);
      el.classList.toggle("hidden", !on);
    };
    show("agent-m-agent", true);
    show("agent-m-agent-b", mid);
    show("agent-m-coordinator", high);
    // 0.9.8 S4 (0b330c39): модель воркеров выбирается на всех уровнях —
    // человек назначает модель саб-исполнителей (sel же собирается ниже),
    // что и воркеры 0/2/4 на basic/mid (SOW HR 1ffb7aa0 0.9.4).
    show("agent-m-worker", !!st.workersEnabled);   // 0.9.20: гейт воркеров
    // 0.9.4 (SOW HR 1ffb7aa0): воркеры (0/2/4) доступны на ВСЕХ уровнях
    // (basic/mid — саб-исполнители, finish-логика); рой доп-агентов — только high.
    show("agent-workers", !!st.workersEnabled);   // 0.9.20: гейт воркеров
    show("agent-workers-count", !!st.workersEnabled);   // 0.9.20: гейт воркеров
    show("agent-workers-mode", !!st.workersEnabled);   // 0.9.20: гейт воркеров
    show("agent-subteam", high);
    show("agent-subteam-size", high);
    show("agent-subteam-mode", high);
    // 0.9.6 W3C-096: доп-рой — только high
    show("agent-extra", high);
    show("agent-extra-size", high);
    // 0.9.20: панель доп. команды видна всегда; состав — по enabled
    h0920Show("agent-extra-team-panel", true);
    h0920ApplyExtraTeamVis();
    kg096SyncExtraTeam();
    kg094SyncTeamWorkers();
  }

  /* 0.9.4 (SOW HR 1ffb7aa0): взаимоисключение «воркеры 0/2/4» vs
     «рой дополнительных агентов» (только high): включение одного снимает
     другое — не должно быть гонки сабов через sqlite. */
  function kg094SyncTeamWorkers() {
    const w = $("agent-workers"), st = $("agent-subteam");
    if (!w || !st) return;
    // рой -> воркеры off
    st.addEventListener("change", () => {
      if (st.checked && w.checked) { w.checked = false; }
    }, { once: false });
    // воркеры (с количеством > 0) -> рой off
    w.addEventListener("change", () => {
      const cnt = $("agent-workers-count");
      const n = parseInt((cnt && cnt.value) || "0", 10);
      if (w.checked && n > 0 && st.checked) { st.checked = false; }
    }, { once: false });
  }

  /* 0.9.6 (d7152571 P0-H2, W3C-096): XOR «доп-рой» (extra_team, extra.sqlite) vs
     «рой дополнительных агентов» (sub_team, workers.sqlite) — оба роя одновременно
     не спавним (решение роя, key_bravo #1838/#1877). */
  function kg096SyncExtraTeam() {
    const ex = $("agent-extra"), st = $("agent-subteam");
    if (!ex || !st) return;
    ex.addEventListener("change", () => {
      if (ex.checked && st.checked) { st.checked = false; }
    }, { once: false });
    st.addEventListener("change", () => {
      if (st.checked && ex.checked) { ex.checked = false; }
    }, { once: false });
  }

  function modeHint(text, isErr) {
    const h = $("agent-mode-hint");
    if (h) {
      h.textContent = text || "";
      h.classList.toggle("kg-err", !!isErr);
    }
  }

  function initModeBlock() {
    const selL = $("agent-level-mode");
    if (selL && !selL.dataset.bound) {
      selL.dataset.bound = "1";
      selL.addEventListener("change", () => applyModeVisibility(selL.value));
    }
    // 0.9.20: доп. команда — переключатель enabled + состав 3..5
    const ete = $("agent-extra-team-enabled");
    if (ete && !ete.dataset.bound) {
      ete.dataset.bound = "1";
      ete.addEventListener("change", () => h0920ApplyExtraTeamVis());
  var etAdd = $("agent-extra-team-add");  // 0.9.21 fix6: +агент в доп. команду (0..5)
  if (etAdd) etAdd.onclick = function () {
    var cur = h0920CollectExtraTeam();
    if (cur.members.length >= 5) { alert("Максимум 5 агентов в доп. команде (БД sqlite)"); return; }
    var nm = "extra" + (cur.members.length + 1);
    cur.members.push({ name: nm, role: "executor", model: "", completion_max_tokens: 1000000, controlled_restart_threshold: 95 });
    if (ete) ete.checked = true;
    h0920RenderExtraTeam({ enabled: true, members: cur.members });
  };
    }
    const etc = $("agent-extra-team-count");
    if (etc && !etc.dataset.bound) {
      etc.dataset.bound = "1";
      etc.addEventListener("change", () => {
        const n = parseInt(etc.value, 10) || 3;
        const cur = h0920CollectExtraTeam();
        const ms = (cur.members || []).slice(0, n);
        while (ms.length < n) ms.push({ name: "extra" + (ms.length + 1),
                                        role: ms.length === 0 ? "coordinator" : "executor",
                                        model: "" });
        h0920RenderExtraTeam({ enabled: !!(ete && ete.checked), members: ms });
      });
    }
    const sv = $("agent-mode-save");
    if (sv && !sv.dataset.bound) {
      sv.dataset.bound = "1";
      sv.addEventListener("click", async () => {
        const lvl = val("agent-level-mode") || "basic";
        const opts = collectModeOpts();
        modeHint("сохранение режима...");
        let r;
        try {
          r = await api().agent_settings_set(lvl, opts, null,
                                             opts.prompts_yaml || null);
        } catch (e) { modeHint("agent_settings_set: " + e, true); return; }
        if (!r || !r.ok) { modeHint((r && r.message) || "не сохранено", true); return; }
        modeHint("режим сохранён" + (r.config_path ? " (" + r.config_path + ")" : ""));
        loadAgentSettings();
      });
    }
  }

  async function taskPauseToggle(t, pause) {
    // 0.9.1 (HR 2deffcc6): ⏸ пауза задачи (status='paused' — вне v_next_runnable)
    try {
      const r = await api().task_pause(t.id, pause);
      if (!r || !r.ok) { tasksHint((r && r.error) || "не выполнено", true); return; }
      tasksHint("задача #" + t.id + (pause ? " на паузе" : " возобновлена"));
      loadTasksView(true);
    } catch (e) { tasksHint("task_pause: " + e, true); }
  }

  // 0.9.7 F3 (d7152571, жалоба 4): level_opts задачи — от УРОВНЯ ЗАДАЧИ, не «Режима».
  function collectModeOptsForLevel(lvl) {
    const opts = collectModeOpts();
    const cap = { basic: 2, mid: 4, high: 4 }[lvl] || 0;
    if (!cap) return opts;
    const wc0 = Math.min(parseInt((opts.workers || {}).count, 10) || 0, cap);
    opts.workers = Object.assign({}, opts.workers || {},
      { enabled: wc0 > 0, count: wc0, mode: (opts.workers || {}).mode || "parallel" });
    if (lvl !== "high") {     // рой/доп-команда — только high (XOR, #1975)
      opts.sub_team = false;
      opts.extra_team = null;
    }
    return opts;
  }

  function collectTaskPayload() {
    // 0.6.1: задача в очередь несёт тот же режим (level_opts)
    // 0.9.20: ВМЕСТО level — min_agents (1..5); level остаётся legacy-полем
    const lvl = taskVal("tk-level") || "basic";
    const minAgents = parseInt(taskVal("tk-min-agents"), 10) || 1;
    const opts = collectModeOptsForLevel(lvl);
    // 0.9.4 (SOW HR 1ffb7aa0): «Модель для задачи (basic/mid)» удалена из формы.
    const p = {
      title: taskVal("tk-title"),
      prompt: taskVal("tk-prompt"),
      level: lvl,
      // 0.9.20: min_agents задачи (1..5) — вместо level
      min_agents: ([1, 2, 3, 4, 5].indexOf(minAgents) >= 0 ? minAgents : 1),
      priority: taskVal("tk-priority") || 5,
      scheduled_at: taskVal("tk-sched"),
      max_cost_rub: taskVal("tk-cost"),
      max_minutes: taskVal("tk-min"),
      // 0.9.17 P8: навык задачи (пусто = без навыка); бэкенд: task_queue.skill
      skill: taskVal("task-skill"),
      level_opts: opts,
    };
    // 0.9.7 F3: локальный выбор воркеров в форме (tk-workers, 0..cap):
    const wCntEl = $("tk-workers");
    // 0.9.7 (key_alfa, G6): ПУСТОЕ поле = «как в Режиме работы агента» — не перекрываем
    // level_opts.workers (иначе воркеры, включённые в режиме, молча обнулялись в задаче).
    if (wCntEl && String(wCntEl.value || "").trim() !== "") {
      const wc = parseInt(wCntEl.value, 10);
      if (!isNaN(wc)) {
        const cap = { basic: 2, mid: 4, high: 4 }[p.level] || 0;
        const wv = cap ? Math.min(Math.max(wc, 0), cap) : 0;
        p.level_opts.workers = Object.assign({}, p.level_opts.workers || {},
          { enabled: wv > 0, count: wv, mode: (p.level_opts.workers || {}).mode || "parallel" });
        if (wv > 0) { p.level_opts.sub_team = false; p.level_opts.extra_team = null; }
      }
    }
    // 0.9.7 F3: рой доп-агентов (high) — XOR с воркерами:
    const etEl = $("tk-extra-team");
    if (etEl && etEl.checked && p.level === "high") {
      p.level_opts.workers = { enabled: false, count: 0, mode: "parallel" };
      p.level_opts.sub_team = false;
      // 0.9.7 G12 (key_alfa): размер роя не хардкодим — берём выбранный в
      // «Режиме» (agent-extra-size), дошедший в level_opts.extra_team.size;
      const etSize0 = parseInt(((p.level_opts.extra_team || {}).size), 10);
      const etSize = (etSize0 === 3 || etSize0 === 5) ? etSize0 : 5;
      p.level_opts.extra_team = Object.assign({}, (p.level_opts.extra_team || {}),
        { enabled: true, size: etSize, mode: "parallel" });
    }
    // 0.9.19 FIX-5 (P5): явный флаг «разрешить доп. воркеров/рой» (по умолчанию
    // СНЯТ). Имя поля ФИКСИРОВАНО: allow_extra — его читает диспетчер (стык FIX-5).
    const aeEl = $("tk-allow-extra");
    p.level_opts.allow_extra = !!(aeEl && aeEl.checked);
    return p;
  }

  function tkWorkersApplyCeiling() {
    // 0.9.7 F3: потолок воркеров по уровню задачи (basic 2 / mid 4 / high 4)
    const lvl = taskVal("tk-level") || "basic";
    const cap = { basic: 2, mid: 4, high: 4 }[lvl] || 0;
    const el = $("tk-workers");
    if (el) {
      el.max = cap;
      const v = parseInt(el.value, 10);
      if (String(el.value || "").trim() !== "" && !isNaN(v) && v > cap) el.value = cap;
    }
    const row = $("tk-extra-team-row");
    if (row) row.style.display = (lvl === "high") ? "" : "none";
    const et = $("tk-extra-team");
    if (et && lvl !== "high") et.checked = false;
  }

  async function taskAdd() {
    const p = collectTaskPayload();
    // 0.9.14 п.7: название опционально (агент назовёт сам при старте)
    if (!p.prompt) { tasksHint("нужен текст задачи", true); return; }
    tasksHint("постановка...");
    let r;
    try { r = await api().task_create(p); }
    catch (e) { tasksHint("task_create: " + e, true); return; }
    if (!r || !r.ok) { tasksHint((r && r.error) || "не поставлено", true); return; }
    /* 0.9.12 B1 */ tasksHint("в очереди: #" + r.id + " (" +
      (r.min_agents != null ? ("min_agents=" + r.min_agents) : r.level) + ")" +
      (r.warning ? "  — ВНИМАНИЕ: " + r.warning : ""), !!r.warning);
    setVal("tk-title", ""); setVal("tk-prompt", "");
    loadTasksView(true);
  }


  /* 0.9.17 P8: список навыков для формы задачи.
     Источник — СУЩЕСТВУЮЩИЙ bridge: api().settings_view() -> view.skills
     (тот же, что рисует раздел «Навыки» в настройках, renderSkills).
     Новых методов JsApi не вводим. Карантинные навыки (quarantine) в
     селект не попадают — их выбор запрещён и в настройках. */
  async function loadTaskSkills() {
    const sel = $("task-skill");
    if (!sel) return;
    let r;
    try { r = await api().settings_view(); } catch (e) { return; }
    if (!r || !r.ok) return;
    const list = (r.view || {}).skills || [];
    const cur = sel.value || "";
    sel.innerHTML = "";
    const o0 = document.createElement("option");
    o0.value = ""; o0.textContent = "без навыка";
    sel.appendChild(o0);
    list.forEach((sk) => {
      if (!sk || !sk.name || sk.quarantine) return;
      const o = document.createElement("option");
      o.value = sk.name;
      o.textContent = sk.name + (sk.description ? " — " + sk.description : "");
      sel.appendChild(o);
    });
    if (cur) sel.value = cur;
    if (sel.value !== cur) sel.value = "";
  }
  
  function initTasks() {
    if (window.__hiveTasksInit) return;
    window.__hiveTasksInit = true;
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("tk-add", "click", taskAdd);
    loadTaskSkills();   // 0.9.17 P8: наполнить селект «Навык» (settings_view.skills)
    const tkLvl = $("tk-level");
    if (tkLvl) tkLvl.addEventListener("change", tkWorkersApplyCeiling);
    // 0.9.20: min_agents в форме задачи (вместо level)
    const tkMin = $("tk-min-agents");
    if (tkMin) tkMin.addEventListener("change", () => {
      try { tkWorkersApplyCeiling(); } catch (e) { /* tolerant */ }
    });
    tkWorkersApplyCeiling();   // начальная установка потолка
    // 0.8.5 s5a (key_alfa): беклог + архив
    on("bl-add", "click", backlogAddFromUI);
    on("ar-refresh", "click", () => loadTasksView(true));
    // 70278415 R1 (key_alfa): выбор модели в форме задачи (basic/mid)
    on("tk-level", "change", () => { /* 0.9.4 D: taskFillMode убрана (Модель для задачи удалена из формы) */
});
    /* 0.9.4 D: taskFillMode убрана (Модель для задачи удалена из формы) */

    on("tk-engine-start", "click", async () => {   // 0.9.8 S3: кнопка «Запустить движок»
      let r;
      try { r = await api().engine_start(); }
      catch (e) { tasksHint("engine_start: " + e, true); return; }
      if (r && r.ok) tasksHint(r.already ? "движок уже работал" : "движок запущен");
      else tasksHint((r && r.error) || "не удалось запустить движок", true);
      loadTasksView(true);
    });
    on("tk-refresh", "click", () => loadTasksView());
    on("tk-wake", "click", async () => {
      let r;
      try { r = await api().task_wake(); } catch (e) { tasksHint("task_wake: " + e, true); return; }
      tasksHint(r && r.ok ? "агент разбужен" : ((r && r.error) || "не разбужен"), !(r && r.ok));
      loadTasksView(true);
    });
  }

  /* ---------------- init (идемпотентно) ---------------- */
  function init() {
    if (window.__hiveAgentInit) return;
    window.__hiveAgentInit = true;
    initTabs();
    // v0.3.3 (81679b76): панель интеграций + копирование ленты
    st.envRemoved = [];
    try { initIntegrations(); } catch (e) { /* не роняем вкладку */ }
    try { initSettings(); } catch (e) { /* v0.5.0: не роняем вкладку */ }
    try { initTasks(); } catch (e) { /* v0.5.2: не роняем вкладку */ }
    try { initSkillsTab(); } catch (e) { /* 0.9.17 P6-UI: не роняем вкладку */ }
    try { initMcpTab(); } catch (e) { /* 0.9.18 P-MCP: не роняем вкладку */ }
    // 0.9.16 P2: крупный шрифт СРАЗУ на старте (до захода в «Настройки»)
    try {
      if (st.settingsView && st.settingsView.ui && st.settingsView.ui.font_scale != null) {
        applyFontScale(st.settingsView.ui.font_scale);
      } else {
        api().settings_view().then((r) => {
          if (r && r.ok && r.ui && r.ui.font_scale != null) applyFontScale(r.ui.font_scale);
        }).catch(() => {});
      }
    } catch (e) { /* не роняем старт */ }
    const cp = $("agent-copy-feed");
    if (cp) cp.addEventListener("click", copyFeed);
    const sf = $("agent-save-feed");
    if (sf) sf.addEventListener("click", saveFeed);
    // 0.8.1 (R1): элементы удалённой вкладки «Агент» — только под if() 
    if ($("agent-add-workdir")) $("agent-add-workdir").addEventListener("click", addWorkdir);
    if ($("agent-refresh-models")) $("agent-refresh-models").addEventListener("click", refreshModels);
    if ($("agent-model")) {
      $("agent-model").addEventListener("change", () => {
        applyCustomVisibility();
        markDirty(true);
        const hint = $("agent-hint");
        const k = modelKindLabel(agentModelValue());
        if (hint) {
          hint.textContent = k
            ? "выбрана не чатная модель (" + k.trim() + ") — агент получит ошибку от API"
            : "модель: " + agentModelValue();
        }
      });
    }
    if ($("agent-give-task")) $("agent-give-task").addEventListener("click", startAgent);
    if ($("agent-tools-toggle")) $("agent-tools-toggle").addEventListener("click", (e) => {
      const tp = $("agent-tools-panel");
      if (tp) tp.classList.toggle("hidden", !e.target.checked);
    });
    if ($("agent-tools-all")) $("agent-tools-all").addEventListener("click", () => {
      $("agent-tools-list").querySelectorAll("input").forEach((b) => (b.checked = true));
      markDirty(true);
    });
    if ($("agent-tools-none")) $("agent-tools-none").addEventListener("click", () => {
      $("agent-tools-list").querySelectorAll("input").forEach((b) => (b.checked = false));
      markDirty(true);
    });
    // v0.3.5 (HR 9ef74cfc): явное сохранение настроек вкладки «Агент»
    ["agent-settings-save", "agent-tools-save"].forEach((id) => {
      const b = $(id);
      if (b) b.addEventListener("click", () => agentSettingsSave());
    });
    if ($("agent-rag-save")) $("agent-rag-save").addEventListener("click", ragSave);
    const ragCard = $("set-rag-card");
    if (ragCard) ragCard.addEventListener("change", () => markDirty(true));
    const tlist = $("agent-tools-list");
    if (tlist) tlist.addEventListener("change", () => markDirty(true));
    const pane = document.querySelector(".agent-settings");
    if (pane) pane.addEventListener("change", () => markDirty(true));
    const polBtn = $("agent-policy-save");
    if (polBtn) polBtn.addEventListener("click", savePolicy);
    // 0.8.1 (R1): блок управления запуском агента — на вкладке «Задачи»;
    // элементы удалённой вкладки только под if() (init обязан выживать)
    if ($("agent-start")) $("agent-start").addEventListener("click", startAgent);
    initModeBlock();   // 0.6.1 (R2/R3): слушатели режима
    if ($("agent-stop")) $("agent-stop").addEventListener("click", () => api().agent_stop());
    if ($("agent-new-session")) $("agent-new-session").addEventListener("click", async () => {
      const r = await api().agent_new_session();
      if (r.ok) {
        const f = feed(); if (f) f.innerHTML = "";
        st.toolRows = {};
        const asx = $("agent-status"); if (asx) asx.textContent = "idle";
      } else {
        const h = $("agent-hint"); if (h) h.textContent = r.message || "";
      }
    });
    if ($("agent-task")) $("agent-task").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        startAgent();
      }
    });
  }

  /* --- v0.3.3 (81679b76): лента -> буфер обмена / файл; панель интеграций --- */
  /* ============ v0.3.3 (81679b76): копирование ленты + панель интеграций ============
     Замечание человека: «поле недоступно для копирования, нужно копировать
     мысли/действия, HR и так далее, чтобы повторно использовать текст агента». */

  function feedText() {
    return (st.feedLog || []).map((b, i) =>
      "[" + (i + 1) + "] " + b.cls + "\n" + (b.text == null ? "" : b.text)
    ).join("\n\n");
  }

  function setFeedHint(txt, bad) {
    const el = $("feed-hint");
    if (el) { el.textContent = txt || ""; el.style.color = bad ? "#ff5c5c" : ""; }
  }

  async function copyFeed() {
    const txt = feedText();
    if (!txt) { setFeedHint("лента пуста"); return; }
    const ok = await window.kgCopy.copyText(txt, $("agent-copy-feed"));
    setFeedHint(ok ? "скопировано (" + txt.length + " символов)"
                  : "не удалось: выделите текст мышкой и нажмите Ctrl+C", !ok);
  }

  async function saveFeed() {
    const txt = feedText();
    if (!txt) { setFeedHint("лента пуста"); return; }
    try {
      const r = await api().save_text_file(txt, "hive_agent_feed.txt");
      setFeedHint(r && r.ok ? "сохранено: " + r.saved : ("не сохранено: " + ((r && r.message) || "")),
                  !(r && r.ok));
    } catch (e) {
      setFeedHint("сохранение недоступно в этой сборке", true);
    }
  }

  /* ---------------- панель «Интеграции и переменные среды» ---------------- */
  const INTEG_FIELDS = {
    jira: { base_url: "integ-jira-base", username: "integ-jira-user" },
    zabbix: { url: "integ-zabbix-url", user: "integ-zabbix-user",
              auth_mode: "integ-zabbix-authmode" },
    confluence: { base_url: "integ-cf-base", username: "integ-cf-user",
                  context_path: "integ-cf-context" },
    itcrm: { base_url: "integ-itcrm-base" },
    http: { allowed_hosts: "integ-http-hosts", timeout: "integ-http-timeout" },
  };
  const INTEG_SECRETS = {
    jira: { token: "integ-jira-token", password: "integ-jira-pass" },
    zabbix: { api_token: "integ-zabbix-token", session_token: "integ-zabbix-session",
              password: "integ-zabbix-pass" },
    itcrm: { token: "integ-itcrm-token" },
    confluence: { token: "integ-cf-token", password: "integ-cf-pass" },
  };

  function setVal(id, v) {
    const el = $(id);
    if (el) el.value = v == null ? "" : v;
  }

  function val(id) {
    const el = $(id);
    return el ? el.value.trim() : "";
  }

  function integHint(txt, bad) {
    const el = $("integ-msg");
    if (el) { el.textContent = txt || ""; el.style.color = bad ? "#ff5c5c" : "#4caf50"; }
  }

  async function integLoad() {
    let r;
    try { r = await api().integ_get(); } catch (e) { return; }
    if (!r || !r.ok) return;
    const S = r.sections || {};
    Object.keys(INTEG_FIELDS).forEach((sec) => {
      const f = (S[sec] || {}).fields || {};
      Object.keys(INTEG_FIELDS[sec]).forEach((key) => {
        let v = f[key];
        if (key === "allowed_hosts" && Array.isArray(v)) v = v.join(", ");
        setVal(INTEG_FIELDS[sec][key], v);
      });
      const sec2 = (S[sec] || {}).secrets || {};
      Object.keys(INTEG_SECRETS[sec] || {}).forEach((key) => {
        const el = $(INTEG_SECRETS[sec][key]);
        if (!el) return;
        el.value = "";
        const m = sec2[key];
        el.placeholder = (m && m.set)
          ? "сохранено " + m.mask + " — пустое поле = не менять"
          : "не задано";
      });
    });
    // http.allowed_hosts живёт в http.secrets? нет — в fields (см. выше).
    renderEnvRows(r.env || []);
    const sum = [];
    ["jira", "zabbix", "itcrm", "confluence"].forEach((s) => {
      const sc = (S[s] || {}).secrets || {};
      const any = Object.keys(sc).some((k) => sc[k] && sc[k].set);
      sum.push(s + (any ? " ✓" : " —"));
    });
    sum.push("env: " + (r.env || []).length);
    const el = $("integ-summary");
    if (el) el.textContent = sum.join(" | ");
  }

  function envRow(name, masked, value) {
    const div = document.createElement("div");
    div.className = "integ-env-row";
    const nm = document.createElement("input");
    nm.className = "nm"; nm.type = "text"; nm.value = name || "";
    nm.placeholder = "ИМЯ_ПЕРЕМЕННОЙ";
    const vl = document.createElement("input");
    vl.className = "vl"; vl.type = "password"; vl.value = value || "";
    vl.placeholder = masked ? (masked + " — пустое = не менять") : "значение";
    if (name) { vl.dataset.kept = "1"; vl.dataset.name = name; }
    const del = document.createElement("button");
    del.type = "button"; del.className = "btn-ghost"; del.textContent = "✕";
    del.title = "Удалить переменную";
    del.addEventListener("click", () => {
      if (name && !st.envRemoved) st.envRemoved = [];
      if (name) st.envRemoved.push(name);
      div.remove();
    });
    div.appendChild(nm); div.appendChild(vl); div.appendChild(del);
    $("integ-env-rows").appendChild(div);
  }

  function renderEnvRows(envList) {
    const box = $("integ-env-rows");
    if (!box) return;
    box.innerHTML = "";
    envList.forEach((e) => envRow(e.name, e.set ? e.mask : "", ""));
  }

  function collectIntegPayload() {
    const hosts = val("integ-http-hosts");
    const payload = {
      sections: {
        jira: {
          fields: { base_url: val("integ-jira-base") },
          secrets: {
            token: val("integ-jira-token"),
            password: val("integ-jira-pass"),
          },
        },
        zabbix: {
          fields: {
            url: val("integ-zabbix-url"),
            user: val("integ-zabbix-user"),
            auth_mode: val("integ-zabbix-authmode"),
          },
          secrets: {
            api_token: val("integ-zabbix-token"),
            session_token: val("integ-zabbix-session"),
            password: val("integ-zabbix-pass"),
          },
        },
        confluence: {
          fields: { base_url: val("integ-cf-base"), username: val("integ-cf-user"),
                    context_path: val("integ-cf-context") },
          secrets: { token: val("integ-cf-token"), password: val("integ-cf-pass") },
        },
        itcrm: {
          fields: { base_url: val("integ-itcrm-base") },
          secrets: { token: val("integ-itcrm-token") },
        },
        http: {
          fields: {
            allowed_hosts: hosts ? hosts.split(",").map((s) => s.trim()).filter(Boolean) : [],
            timeout: val("integ-http-timeout") ? parseInt(val("integ-http-timeout"), 10) : "",
          },
        },
      },
      env: [],
      env_remove: st.envRemoved || [],
    };
    // username Jira — обычный логин (не секрет), едет в fields
    const uname = val("integ-jira-user");
    if (uname) payload.sections.jira.fields.username = uname;

    document.querySelectorAll("#integ-env-rows .integ-env-row").forEach((row) => {
      const nm = row.querySelector(".nm").value.trim();
      const vlEl = row.querySelector(".vl");
      const vl = vlEl.value;
      if (!nm) return;
      if (!vl && vlEl.dataset.kept === "1") return;   // не меняем
      payload.env.push({ name: nm, value: vl });
    });
    return payload;
  }

  async function integSave() {
    integHint("сохранение...");
    let r;
    try { r = await api().integ_save(collectIntegPayload()); }
    catch (e) { integHint("ошибка вызова: " + e, true); return; }
    if (!r || !r.ok) { integHint((r && r.message) || "не сохранено", true); return; }
    st.envRemoved = [];
    integHint("сохранено: " + (r.changed || []).join(", ") +
              (r.dropped && r.dropped.length ? " (отброшено: " + r.dropped.join(",") + ")" : "") +
              "; конфиг: " + (r.config_path || ""));
    integLoad();
  }

  async function integTest(target, btn) {
    const old = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "проверка..."; }
    let r;
    try { r = await api().integ_test(target); }
    catch (e) { integHint("ошибка: " + e, true); return; }
    if (btn) { btn.disabled = false; btn.textContent = old; }
    integHint((r && r.ok ? "✓ " : "✗ ") + ((r && r.message) || "нет ответа"), !(r && r.ok));
  }

  function initIntegrations() {
    if (window.__kgIntegInit) return;
    window.__kgIntegInit = true;
    const tg = $("integ-toggle");
    if (tg) tg.addEventListener("click", () => {
      const p = $("integ-panel");
      if (!p) return;   // 0.8.1 (R1): панель удалена вместе с вкладкой «Агент»
      const show = p.classList.contains("hidden");
      p.classList.toggle("hidden", !show);
      if (show) integLoad();
    });
    const sv = $("integ-save");
    if (sv) sv.addEventListener("click", integSave);
    const svTop = $("integ-save-top");   // v0.3.5: та же кнопка — на виду, вверху панели
    if (svTop) svTop.addEventListener("click", integSave);
    const ad = $("integ-env-add");
    if (ad) ad.addEventListener("click", () => {
      const nm = val("integ-env-name"), vl = val("integ-env-value");
      if (!nm) { integHint("введите имя переменной", true); return; }
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(nm)) {
        integHint("имя: латиница, цифры, подчёркивание, без пробелов", true); return;
      }
      envRow(nm, "", vl);
      setVal("integ-env-name", ""); setVal("integ-env-value", "");
    });
    const zp = $("integ-zabbix-portal");
    if (zp) zp.addEventListener("click", async () => {
      const r = await api().integ_open_portal("zabbix");
      integHint((r && r.ok ? "✓ " : "✗ ") + ((r && r.message) || ""), !(r && r.ok));
    });
    document.querySelectorAll(".integ-test").forEach((b) =>
      b.addEventListener("click", () => integTest(b.dataset.target, b)));
  }


  window.addEventListener("pywebviewready", init);
  if (document.readyState !== "loading") init();
  else document.addEventListener("DOMContentLoaded", init);
})();
// 0.8.5 P1: кнопка «Инициализировать БД» (создать схемы в выбранном каталоге)
(function () {
  const btn = document.getElementById("set-db-init");
  if (!btn) return;
  btn.addEventListener("click", async function () {
    const api = window.pywebview && window.pywebview.api;
    if (!api) { btn.textContent = "✗ нет pywebview"; return; }
    const sq = ((document.getElementById("set-sqlite") || {}).value || "").trim();
    const sub = ((document.getElementById("set-subdb") || {}).value || "").trim();
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "… создаю";
    try {
      const r = await api.db_init(sq, sub);
      if (r && r.ok) {
        // 0.9.7 F2-UX (d7152571, жалоба 2): предупреждение при смене пути БД
        let msg = "✓ " + (r.main_db || "БД") + " готова" + (r.sub_created ? " (+суб-БД)" : "");
        if (r.db_path_changed_from) {
          msg = "⚠ ПУТЬ ИЗМЕНЁН: " + r.db_path_changed_from + " → " + r.main_db +
                ". Задачи прежней базы см. в старом файле SQLite.";
        }
        btn.textContent = msg;
      } else {
        btn.textContent = "✗ " + ((r && r.error) || "ошибка");
      }
    } catch (e) {
      btn.textContent = "✗ " + (e && e.message ? e.message : e);
    } finally {
      setTimeout(function () { btn.disabled = false; btn.textContent = old; }, 4000);
    }
  });
})();

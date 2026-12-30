# -*- coding: utf-8 -*-
r"""apply_ui_c3_p6_v0917.py — HIVE 0.9.17, ЦИКЛ-3, P6-UI: отдельная вкладка «Навыки (Skills)».

Замечание человека: «идеально вынести настройки со скиллами отдельно во вкладку —
наборы инструментов одно, скилы другое, mcp третье».

Что делает (только ui/**; hive_agent/** и v05_dev/test_*.py — зона key_dsf4):
  1) ui/index.html: таб-кнопка <button class="tab" data-tab="skills">Навыки</button>
     рядом с «Архив» + панель #tab-skills (список каталогов навыков, путь каталога,
     «Создать пример» security/doc_writer/postgres_expert, «Добавить каталог…»,
     read-only просмотр SKILL.md).
  2) ui/index.html: разделы «Инструменты агента» / «MCP-серверы» / «Навыки» РАЗВЕДЕНЫ:
     MCP-серверы вынесены из «Инструментов агента» в собственный <details>,
     «Расширения: НАВЫКИ» + #set-skills из настроек убраны (навыки — на вкладке),
     вместо них — <details> «Навыки (Skills)» с кнопкой перехода на вкладку.
  3) ui/agent.js: renderSkills() рисует в #sk-list (вкладка), а не в #set-skills;
     добавлены loadSkillsTab(), skillRead(), skillCreateExample(), skillAddDir(),
     skillDelete(), initSkillsTab(); вкладка добавлена в initTabs() и init().

ДАННЫЕ СПИСКА — существующий bridge api().settings_view() -> view.skills
(новых ОБЯЗАТЕЛЬНЫХ методов не вводим). Операции с каталогом — ОПЦИОНАЛЬНЫЕ методы
моста (их добавляет key_dsf4 в ЦИКЛЕ-4): skills_dir(), skill_read(name),
skill_create_example(kind), skill_add_dir(), skill_delete(name), skills_dir_open().
Все вызовы защищены typeof-проверкой: метода нет -> подсказка человеку, вкладка жива.

EOL: файлы читаются в bytes, EOL определяется по первым 4096 байтам (b'\r\n'),
текст нормализуется в LF для сверки якорей и возвращается к исходному EOL при записи
(эталон — v05_dev/apply_crlf_batch_v0917.py). Скрипт корректен и для CRLF, и для LF.

Формат: fail-closed anchor-patch — ВСЕ якоря проверяются ДО любой записи;
count(anchor)!=1 -> sys.exit(2) и НИЧЕГО не пишется; запись .tmp -> os.replace;
печать «OK <file> <n> hunk(s) applied».

Запуск: python apply_ui_c3_p6_v0917.py [ROOT]   (ROOT по умолчанию = родитель v05_dev)
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# --------------------------------------------------------------------------- #
# index.html — 1) таб-кнопка «Навыки»
# --------------------------------------------------------------------------- #
HTML_NAV_ANCHOR = r"""      <button class="tab" data-tab="archive">Архив</button>
    </nav>
"""

HTML_NAV_REPL = r"""      <button class="tab" data-tab="archive">Архив</button>
      <!-- 0.9.17 P6-UI: «Навыки» — ОТДЕЛЬНАЯ вкладка (наборы инструментов / навыки / MCP — три разных раздела) -->
      <button class="tab" data-tab="skills">Навыки</button>
    </nav>
"""

# --------------------------------------------------------------------------- #
# index.html — 2) панель #tab-skills перед вкладкой «Настройки»
# --------------------------------------------------------------------------- #
HTML_PANEL_ANCHOR = r"""    <!-- v0.5.0 (199251a8): вкладка «Настройки» — единый экран (S2/S7, kg_settings) -->
    <div id="tab-settings" class="tab-panel hidden">
"""

HTML_PANEL_REPL = r"""    <!-- 0.9.17 P6-UI: вкладка «Навыки (Skills)» — ОТДЕЛЬНАЯ от «Инструменты агента»
         и «MCP-серверы» (замечание человека: наборы инструментов одно, скилы другое,
         mcp третье). Список — api().settings_view().skills (тот же bridge, что рисовал
         раздел «Навыки» в настройках); каталог навыка skills/<name>/SKILL.md +
         references/, scripts/ (формат вводит бэкенд, key_dsf4 ЦИКЛ-4). -->
    <div id="tab-skills" class="tab-panel hidden">
      <div class="agent-wrap">
        <div class="settings-grid">
          <section class="settings-sec tk-wide">
            <h3>Навыки (Skills) <button id="sk-refresh" class="btn-ghost" type="button" title="Обновить">⟳</button></h3>
            <div class="hint">Навык = каталог <code>skills/&lt;имя&gt;/SKILL.md</code> (frontmatter name/description,
              тело — промпт) + <code>references/</code>, <code>scripts/</code>. Активный навык добавляет свой
              промпт к системному и может сузить инструменты. Карантин (danger-скан) — навык виден, но выбрать нельзя.</div>
            <div class="tk-row">
              <label>Каталог навыков <input id="sk-dir" type="text" readonly placeholder="(путь появится после загрузки)"></label>
              <button id="sk-dir-open" class="btn-ghost" type="button" title="Открыть каталог навыков">📂</button>
            </div>
            <div id="sk-list"></div>
            <h3>Создать пример навыка</h3>
            <div class="tk-row">
              <button id="sk-ex-security" class="btn-secondary" type="button">security</button>
              <button id="sk-ex-doc-writer" class="btn-secondary" type="button">doc_writer</button>
              <button id="sk-ex-postgres-expert" class="btn-secondary" type="button">postgres_expert</button>
              <button id="sk-add-dir" class="btn-secondary" type="button">＋ Добавить каталог…</button>
              <span id="sk-hint" class="hint"></span>
            </div>
            <h3>Просмотр SKILL.md <span class="hint">(read-only)</span></h3>
            <div id="sk-view-path" class="hint"></div>
            <pre id="sk-view" class="sk-view">выберите навык в списке выше → кнопка «SKILL.md»</pre>
          </section>
        </div>
      </div>
    </div>

    <!-- v0.5.0 (199251a8): вкладка «Настройки» — единый экран (S2/S7, kg_settings) -->
    <div id="tab-settings" class="tab-panel hidden">
"""

# --------------------------------------------------------------------------- #
# index.html — 3) развести «Инструменты агента» / «MCP-серверы» / «Навыки»
# --------------------------------------------------------------------------- #
HTML_SPLIT_ANCHOR = r"""              <h3>Расширения: MCP-серверы <span class="hint">0.9.3 (47aa6c4c): конфиг в config.json → «mcp» (см. config.example.json); включение/выключение и перезапуск — здесь; вызов любого MCP-инструмента агентом — только через подтверждение человека</span></h3>
              <div id="set-mcp-servers"></div>
              <h3>Расширения: НАВЫКИ <span class="hint">0.9.3 (47aa6c4c): YAML-файлы skills/*.yaml рядом с config.json (поставляемые — v05_dev/skills); активный навык добавляет свой промпт к системному и может сузить инструменты (tools_allow/levels); загрузка проходит danger-сканер</span></h3>
              <div id="set-skills"></div>

            </section></details>
"""

HTML_SPLIT_REPL = r"""            </section></details>
            <!-- 0.9.17 P6-UI: MCP-серверы — ОТДЕЛЬНЫЙ раздел (не внутри «Инструменты агента»);
                 навыки вынесены в отдельную вкладку «Навыки» (три раздела не смешиваются). -->
            <details class="settings-acc"><summary>MCP-серверы</summary><section class="settings-sec">
              <h3>MCP-серверы <span class="hint">0.9.3 (47aa6c4c): конфиг в config.json → «mcp» (см. config.example.json); включение/выключение и перезапуск — здесь; вызов любого MCP-инструмента агентом — только через подтверждение человека</span></h3>
              <div id="set-mcp-servers"></div>
            </section></details>
            <details class="settings-acc"><summary>Навыки (Skills)</summary><section class="settings-sec">
              <h3>Навыки (Skills)</h3>
              <div class="hint">0.9.17 P6-UI: навыки вынесены в ОТДЕЛЬНУЮ вкладку «Навыки» —
                наборы инструментов (здесь), навыки (там) и MCP-серверы (раздел выше) не смешиваются.</div>
              <button id="set-skills-goto" class="btn-secondary" type="button">Открыть вкладку «Навыки»</button>
            </section></details>
"""

# --------------------------------------------------------------------------- #
# agent.js — 1) renderSkills рисует на вкладке (#sk-list), а не в настройках
# --------------------------------------------------------------------------- #
JS_SKBOX_ANCHOR = r"""  function renderSkills(list, active) {
    const box = $("set-skills");
    if (!box) return;
"""

JS_SKBOX_REPL = r"""  function renderSkills(list, active) {
    // 0.9.17 P6-UI: навыки рисуются на ОТДЕЛЬНОЙ вкладке «Навыки» (#sk-list);
    // #set-skills из настроек убран — инструменты / навыки / MCP не смешиваются.
    const box = $("sk-list") || $("set-skills");
    if (!box) return;
"""

# --------------------------------------------------------------------------- #
# agent.js — 2) путь к каталогу навыка в строке списка
# --------------------------------------------------------------------------- #
JS_SKPATH_ANCHOR = r"""        ((sk.tools_allow && sk.tools_allow.length) ? " · инструменты: " + esc(sk.tools_allow.join(", ")) : "") +
        "</div>";
"""

JS_SKPATH_REPL = r"""        ((sk.tools_allow && sk.tools_allow.length) ? " · инструменты: " + esc(sk.tools_allow.join(", ")) : "") +
        "</div>" +
        // 0.9.17 P6-UI: путь к каталогу навыка (skills/<name>/SKILL.md + references/, scripts/)
        ((sk.dir || sk.path) ? "<div class='hint'>каталог: " + esc(sk.dir || sk.path) + "</div>" : "");
"""

# --------------------------------------------------------------------------- #
# agent.js — 3) кнопки «SKILL.md» (read-only) и «Удалить» у выбираемого навыка
# --------------------------------------------------------------------------- #
JS_SKBTN_ANCHOR = r"""            const r = await api().agent_skill_set(isOn ? "" : sk.name);
            if (r && r.ok) { loadSettingsView(); }
            else { alert((r && r.message) || "не удалось"); }
          } catch (e) { alert("agent_skill_set: " + e); }
        });
        row.appendChild(b);
      } else {
"""

JS_SKBTN_REPL = r"""            const r = await api().agent_skill_set(isOn ? "" : sk.name);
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
"""

# --------------------------------------------------------------------------- #
# agent.js — 4) у заблокированного (карантин) навыка — тоже просмотр SKILL.md
# --------------------------------------------------------------------------- #
JS_SKLOCK_ANCHOR = r"""        lb.title = "причина: " + (sk.quarantine || "неизвестно");
        row.appendChild(lb);
      }
"""

JS_SKLOCK_REPL = r"""        lb.title = "причина: " + (sk.quarantine || "неизвестно");
        row.appendChild(lb);
        // 0.9.17 P6-UI: карантинный навык виден, SKILL.md можно посмотреть (read-only)
        const rb2 = document.createElement("button");
        rb2.className = "btn-ghost";
        rb2.textContent = "SKILL.md";
        rb2.title = "read-only просмотр SKILL.md";
        rb2.addEventListener("click", () => skillRead(sk.name));
        row.appendChild(rb2);
      }
"""

# --------------------------------------------------------------------------- #
# agent.js — 5) новые функции вкладки «Навыки» (после renderSkills)
# --------------------------------------------------------------------------- #
JS_FUNCS_ANCHOR = r"""      box.appendChild(row);
    });
  }

  function renderSettingsTools(v) {
"""

JS_FUNCS_REPL = r"""      box.appendChild(row);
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

  function initSkillsTab() {
    if (window.__hiveSkillsTabInit) return;
    window.__hiveSkillsTabInit = true;
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("sk-refresh", "click", () => loadSkillsTab());
    on("sk-ex-security", "click", () => skillCreateExample("security"));
    on("sk-ex-doc-writer", "click", () => skillCreateExample("doc_writer"));
    on("sk-ex-postgres-expert", "click", () => skillCreateExample("postgres_expert"));
    on("sk-add-dir", "click", () => skillAddDir());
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

  function renderSettingsTools(v) {
"""

# --------------------------------------------------------------------------- #
# agent.js — 6) вкладка в списке переключаемых панелей
# --------------------------------------------------------------------------- #
JS_TABLIST_ANCHOR = r"""        ["tab-chat", "tab-settings", "tab-tasks", "tab-backlog", "tab-archive"].forEach((id) => {
"""

JS_TABLIST_REPL = r"""        ["tab-chat", "tab-settings", "tab-tasks", "tab-backlog", "tab-archive", "tab-skills"].forEach((id) => {
"""

# --------------------------------------------------------------------------- #
# agent.js — 7) загрузка вкладки при клике
# --------------------------------------------------------------------------- #
JS_TABCLICK_ANCHOR = r"""        if (name === "settings") { loadSettingsView(); loadRagCard(); loadModeBlock(); }
"""

JS_TABCLICK_REPL = r"""        if (name === "settings") { loadSettingsView(); loadRagCard(); loadModeBlock(); }
        if (name === "skills") { loadSkillsTab(); }   // 0.9.17 P6-UI: вкладка «Навыки»
"""

# --------------------------------------------------------------------------- #
# agent.js — 8) init(): слушатели вкладки «Навыки»
# --------------------------------------------------------------------------- #
JS_INIT_ANCHOR = r"""    try { initTasks(); } catch (e) { /* v0.5.2: не роняем вкладку */ }
"""

JS_INIT_REPL = r"""    try { initTasks(); } catch (e) { /* v0.5.2: не роняем вкладку */ }
    try { initSkillsTab(); } catch (e) { /* 0.9.17 P6-UI: не роняем вкладку */ }
"""

HUNKS = [
    (os.path.join("ui", "index.html"), HTML_NAV_ANCHOR, HTML_NAV_REPL),
    (os.path.join("ui", "index.html"), HTML_PANEL_ANCHOR, HTML_PANEL_REPL),
    (os.path.join("ui", "index.html"), HTML_SPLIT_ANCHOR, HTML_SPLIT_REPL),
    (os.path.join("ui", "agent.js"), JS_SKBOX_ANCHOR, JS_SKBOX_REPL),
    (os.path.join("ui", "agent.js"), JS_SKPATH_ANCHOR, JS_SKPATH_REPL),
    (os.path.join("ui", "agent.js"), JS_SKBTN_ANCHOR, JS_SKBTN_REPL),
    (os.path.join("ui", "agent.js"), JS_SKLOCK_ANCHOR, JS_SKLOCK_REPL),
    (os.path.join("ui", "agent.js"), JS_FUNCS_ANCHOR, JS_FUNCS_REPL),
    (os.path.join("ui", "agent.js"), JS_TABLIST_ANCHOR, JS_TABLIST_REPL),
    (os.path.join("ui", "agent.js"), JS_TABCLICK_ANCHOR, JS_TABCLICK_REPL),
    (os.path.join("ui", "agent.js"), JS_INIT_ANCHOR, JS_INIT_REPL),
]


def _die(code, msg):
    sys.stderr.write("FAIL: %s\n" % msg)
    sys.exit(code)


def _read_text(path):
    """(text_lf, eol) — читаем bytes, определяем EOL, нормализуем в LF."""
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    text = raw.decode("utf-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, eol


def _write_text(path, text, eol):
    if eol != "\n":
        text = text.replace("\n", eol)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(text.encode("utf-8"))
    os.replace(tmp, path)


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        _die(2, "ROOT не найден: %s" % root)

    # --- 1. ПРОВЕРКА ВСЕХ ЯКОРЕЙ ДО ЗАПИСИ (fail-closed) ------------------- #
    texts = {}
    eols = {}
    counts = {}
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            _die(2, "файл не найден: %s" % path)
        if rel not in texts:
            texts[rel], eols[rel] = _read_text(path)
            counts[rel] = 0
        n = texts[rel].count(anchor)
        if n != 1:
            _die(2, "anchor в %s встречается %d раз (нужно ровно 1): %r"
                 % (rel, n, anchor[:140]))
        texts[rel] = texts[rel].replace(anchor, repl, 1)
        counts[rel] += 1

    # --- 2. ЗАПИСЬ (tmp -> os.replace, EOL возвращается) ------------------- #
    for rel, new in texts.items():
        path = os.path.join(root, rel)
        _write_text(path, new, eols[rel])
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel, counts[rel], "CRLF" if eols[rel] == "\r\n" else "LF"))

    # --- 3. КОНТРОЛЬ ------------------------------------------------------- #
    html = texts.get(os.path.join("ui", "index.html"), "")
    js = texts.get(os.path.join("ui", "agent.js"), "")
    if 'data-tab="skills"' not in html or 'id="tab-skills"' not in html:
        _die(3, 'в ui/index.html нет data-tab="skills"/id="tab-skills"')
    if 'id="sk-list"' not in html:
        _die(3, 'в ui/index.html нет id="sk-list"')
    if 'id="set-skills"' in html:
        _die(3, 'в ui/index.html остался id="set-skills" (навыки должны быть на вкладке)')
    if "loadSkillsTab" not in js or "initSkillsTab" not in js:
        _die(3, "в ui/agent.js нет loadSkillsTab/initSkillsTab")
    if '"tab-skills"' not in js:
        _die(3, 'в ui/agent.js нет "tab-skills" в списке панелей')
    if "НАТО" in html or "НАТО" in js:
        _die(3, "в ui/** вернулось слово «НАТО» (P4 запрещает)")
    print("OK P6-UI applied: %d hunk(s)" % len(HUNKS))


if __name__ == "__main__":
    main()

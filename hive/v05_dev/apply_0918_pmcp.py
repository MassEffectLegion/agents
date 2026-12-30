# -*- coding: utf-8 -*-
"""apply_0918_pmcp.py — 0.9.18 P-MCP: полноправная вкладка «MCP» рядом с «Навыки».

ТЗ 0.9.18 P-MCP (мастер 40e8a200_0918_apply_master.md, раздел P-MCP):
  * ui/index.html — вкладка «MCP» (шаблон = #tab-skills L277 / табы L54-55):
    таблица серверов + add/remove (name, transport stdio|http, command/url, args);
    раздел <details> «MCP-серверы» (L487-490) -> ссылка на вкладку.
  * ui/agent.js — initMcpTab (шаблон initSkillsTab L1139) + loadMcpTab/renderMcpTab;
    УЖЕ ЕСТЬ renderMcpServers L930 (box #set-mcp-servers) — НЕ дублируем, вкладка
    рисует свой список (#mcp-list) по тем же данным settings_view().mcp_servers.
  * v05_dev/kg_settings.py — НОВЫЕ методы mcp_add/mcp_remove -> app_settings
    `mcp.servers.<name>.*` (hot-reload <=1.5 c, watcher settings_store).
  * hive_agent/mcp/config.py — McpConfig.from_dict: принимать mcp.servers ОБЪЕКТОМ
    (dotted-ключи app_settings) наравне с МАССИВОМ (config.json).

ПОЧЕМУ ОБЪЕКТ: app_settings — key-value с dotted-путями, поэтому
`mcp.servers.<name>.command` разворачивается в СЛОВАРЬ {name: {...}}, а
McpConfig.from_dict (L239) ждал МАССИВ (servers_raw = raw.get("servers", [])).
Ханк #8 конвертирует объект -> массив (имя берётся из ключа, если не задано в теле).
Нулевая регрессия: массив из config.json работает как раньше.

ЧТО НЕ ВХОДИТ В ЭТОТ СКРИПТ (граница честности):
  * JsApi-обёртки mcp_add/mcp_remove в agent_tab.py (_JS_METHODS) — файл НЕ мой
    (P-INT: key_qlm53). Без них UI покажет подсказку «метод моста ещё не добавлен».
  * Чтение mcp из effective_config: ПРОВЕРЕНО — hive_agent/config.py:load_config
    УЖЕ спрашивает settings_store.effective_config (0.9.17 P1), поэтому секция mcp
    из app_settings подхватывается без правок. Отдельный ханк не нужен.

Семантика (эталон v05_dev/apply_c3_p3_v0917.py):
  bytes -> детект EOL (CRLF/LF) -> LF-норм -> fail-closed: ВСЕ якоря РОВНО 1
  (count != 1 -> print FAIL + return 2, файл НЕ тронут) -> replace -> возврат
  EOL -> .tmp -> os.replace. Печать: OK <file> <n> hunk(s) applied (EOL=...).

Запуск:
  python apply_0918_pmcp.py --dry-run
  python apply_0918_pmcp.py [путь_к_дереву]        # default 5ed01204_0917_work
Порядок прогона 0.9.18: pint -> pvis -> pmcp -> pskills -> pcfg -> ver.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

# ============================== ui/index.html ============================= #
# Hunk 1: кнопка вкладки «MCP» рядом с «Навыки» (табы L54-55).
HTML_TAB_ANCHOR = (
    "      <button class=\"tab\" data-tab=\"skills\">Навыки</button>\n"
    "    </nav>\n"
)
HTML_TAB_REPL = (
    "      <button class=\"tab\" data-tab=\"skills\">Навыки</button>\n"
    "      <!-- 0.9.18 P-MCP: «MCP» — полноправная вкладка рядом с «Навыки» -->\n"
    "      <button class=\"tab\" data-tab=\"mcp\">MCP</button>\n"
    "    </nav>\n"
)

# Hunk 2: панель #tab-mcp (шаблон = #tab-skills L277).
HTML_PANEL_ANCHOR = (
    "            <pre id=\"sk-view\" class=\"sk-view\">выберите навык в списке выше → кнопка «SKILL.md»</pre>\n"
    "          </section>\n"
    "        </div>\n"
    "      </div>\n"
    "    </div>\n"
)
HTML_PANEL_REPL = HTML_PANEL_ANCHOR + (
    "\n"
    "    <!-- 0.9.18 P-MCP: вкладка «MCP» — полноправная (рядом с «Навыки»): список серверов\n"
    "         + добавление/удаление (name, transport stdio|http, command/url, args).\n"
    "         Данные — settings_view().mcp_servers (тот же bridge, что рисовал раздел в настройках). -->\n"
    "    <div id=\"tab-mcp\" class=\"tab-panel hidden\">\n"
    "      <div class=\"agent-wrap\">\n"
    "        <div class=\"settings-grid\">\n"
    "          <section class=\"settings-sec tk-wide\">\n"
    "            <h3>MCP-серверы <button id=\"mcp-refresh\" class=\"btn-ghost\" type=\"button\" title=\"Обновить\">⟳</button></h3>\n"
    "            <div class=\"hint\">MCP-сервер = внешний процесс (stdio) или HTTP-эндпоинт, чьи инструменты агент видит как\n"
    "              <code>mcp:&lt;сервер&gt;/&lt;инструмент&gt;</code>. Вызов любого MCP-инструмента — только через подтверждение человека.</div>\n"
    "            <div id=\"mcp-list\"></div>\n"
    "            <h3>Добавить MCP-сервер</h3>\n"
    "            <div class=\"tk-row\">\n"
    "              <label>Имя <input id=\"mcp-name\" type=\"text\" placeholder=\"например filesystem\"></label>\n"
    "              <label>Транспорт\n"
    "                <select id=\"mcp-transport\">\n"
    "                  <option value=\"stdio\">stdio</option>\n"
    "                  <option value=\"http\">http</option>\n"
    "                </select>\n"
    "              </label>\n"
    "            </div>\n"
    "            <div class=\"tk-row\">\n"
    "              <label>command <input id=\"mcp-command\" type=\"text\" placeholder=\"npx / python / путь к exe\"></label>\n"
    "              <label>url <input id=\"mcp-url\" type=\"text\" placeholder=\"http://127.0.0.1:8080/mcp\"></label>\n"
    "            </div>\n"
    "            <div class=\"tk-row\">\n"
    "              <label>args <input id=\"mcp-args\" type=\"text\" placeholder=\"-y @modelcontextprotocol/server-filesystem C:/work\"></label>\n"
    "              <button id=\"mcp-add\" class=\"btn-primary\" type=\"button\">＋ Добавить</button>\n"
    "              <span id=\"mcp-hint\" class=\"hint\"></span>\n"
    "            </div>\n"
    "          </section>\n"
    "        </div>\n"
    "      </div>\n"
    "    </div>\n"
)

# Hunk 3: <details> «MCP-серверы» в настройках -> ссылка на вкладку.
# Anchor — ТОЛЬКО строка <h3> (НЕ трогает <div id="set-mcp-servers">: его якорь
# занят P-VIS, пересечение запрещено планом координатора).
HTML_DETAILS_ANCHOR = (
    "              <h3>MCP-серверы <span class=\"hint\">0.9.3 (47aa6c4c): конфиг в config.json → «mcp» (см. config.example.json); включение/выключение и перезапуск — здесь; вызов любого MCP-инструмента агентом — только через подтверждение человека</span></h3>\n"
)
HTML_DETAILS_REPL = HTML_DETAILS_ANCHOR + (
    "              <div class=\"hint\">0.9.18 P-MCP: полноправная вкладка «MCP» —\n"
    "                <button id=\"set-mcp-goto\" class=\"btn-secondary\" type=\"button\">Открыть вкладку «MCP»</button></div>\n"
)

# =============================== ui/agent.js ============================== #
# Hunk 4: initTabs — добавить tab-mcp в список панелей + вызов loadMcpTab.
JS_TABS_ANCHOR = (
    "        [\"tab-chat\", \"tab-settings\", \"tab-tasks\", \"tab-backlog\", \"tab-archive\", \"tab-skills\"].forEach((id) => {\n"
    "          const p = $(id);\n"
    "          if (p) p.classList.toggle(\"hidden\", id !== \"tab-\" + name);\n"
    "        });\n"
    "        if (name === \"settings\") { loadSettingsView(); loadRagCard(); loadModeBlock(); }\n"
    "        if (name === \"skills\") { loadSkillsTab(); }   // 0.9.17 P6-UI: вкладка «Навыки»\n"
)
JS_TABS_REPL = (
    "        [\"tab-chat\", \"tab-settings\", \"tab-tasks\", \"tab-backlog\", \"tab-archive\", \"tab-skills\", \"tab-mcp\"].forEach((id) => {\n"
    "          const p = $(id);\n"
    "          if (p) p.classList.toggle(\"hidden\", id !== \"tab-\" + name);\n"
    "        });\n"
    "        if (name === \"settings\") { loadSettingsView(); loadRagCard(); loadModeBlock(); }\n"
    "        if (name === \"skills\") { loadSkillsTab(); }   // 0.9.17 P6-UI: вкладка «Навыки»\n"
    "        if (name === \"mcp\") { loadMcpTab(); }   // 0.9.18 P-MCP: вкладка «MCP»\n"
)

# Hunk 5: init() — поднять initMcpTab рядом с initSkillsTab.
JS_INIT_ANCHOR = (
    "    try { initSkillsTab(); } catch (e) { /* 0.9.17 P6-UI: не роняем вкладку */ }\n"
)
JS_INIT_REPL = JS_INIT_ANCHOR + (
    "    try { initMcpTab(); } catch (e) { /* 0.9.18 P-MCP: не роняем вкладку */ }\n"
)

# Hunk 6: новые функции вкладки «MCP» (вставка перед renderSettingsTools).
JS_FUNC_ANCHOR = (
    "  function renderSettingsTools(v) {\n"
)
JS_FUNC_REPL = (
    "  /* ---------------- 0.9.18 P-MCP: вкладка «MCP» ---------------- */\n"
    "  // Данные — settings_view().mcp_servers (тот же bridge, что рисовал раздел\n"
    "  // «MCP-серверы» в настройках). Операции — ОПЦИОНАЛЬНЫЕ методы моста:\n"
    "  // mcp_add(name, transport, command, url, args), mcp_remove(name),\n"
    "  // mcp_set_enabled(name, enabled), mcp_restart(name). Метода нет -> подсказка.\n"
    "  function mcpHint(msg, bad) {\n"
    "    const el = $(\"mcp-hint\");\n"
    "    if (!el) return;\n"
    "    el.textContent = msg || \"\";\n"
    "    el.style.color = bad ? \"#e05d5d\" : \"\";\n"
    "  }\n"
    "\n"
    "  function mcpApi(name) {\n"
    "    try {\n"
    "      const a = api();\n"
    "      return (a && typeof a[name] === \"function\") ? a[name].bind(a) : null;\n"
    "    } catch (e) { return null; }\n"
    "  }\n"
    "\n"
    "  async function loadMcpTab() {\n"
    "    let r;\n"
    "    try { r = await api().settings_view(); }\n"
    "    catch (e) { mcpHint(\"settings_view: \" + e, true); return; }\n"
    "    if (!r || !r.ok) { mcpHint((r && r.error) || \"нет ответа бэкенда\", true); return; }\n"
    "    const v = r.view || {};\n"
    "    st.settingsView = v;\n"
    "    renderMcpTab(v.mcp_servers || []);\n"
    "    mcpHint(\"\");\n"
    "  }\n"
    "\n"
    "  function renderMcpTab(list) {\n"
    "    const box = $(\"mcp-list\");\n"
    "    if (!box) return;\n"
    "    box.innerHTML = \"\";\n"
    "    if (!list.length) {\n"
    "      box.innerHTML = '<span class=\"hint\">MCP-серверы не настроены — добавьте ниже (name, transport stdio|http, command/url, args)</span>';\n"
    "      return;\n"
    "    }\n"
    "    const stName = { disabled: \"выключен\", starting: \"запуск…\", initializing: \"инициализация…\",\n"
    "      ready: \"готов\", restarting: \"перезапуск\", stopping: \"остановка\", stopped: \"остановлен\",\n"
    "      failed: \"ошибка\" };\n"
    "    list.forEach((s) => {\n"
    "      const row = document.createElement(\"div\");\n"
    "      row.className = \"set-integ-row\";\n"
    "      row.innerHTML =\n"
    "        \"<h4>\" + esc(s.name || \"\") + \" <span class='hint'>\" +\n"
    "        esc(stName[s.status] || s.status || \"\") +\n"
    "        (s.tools != null ? \" · инструментов: \" + s.tools : \"\") +\n"
    "        (s.hidden ? \" (скрыто \" + s.hidden + \")\" : \"\") + \"</span></h4>\" +\n"
    "        \"<div class='hint'>\" + esc(s.command || \"\") +\n"
    "        (s.enabled ? \"\" : \" · выключен\") +\n"
    "        (s.last_error ? \" · \" + esc(s.last_error) : \"\") + \"</div>\";\n"
    "      const mk = (label, cls, fn) => {\n"
    "        const b = document.createElement(\"button\");\n"
    "        b.className = cls; b.type = \"button\"; b.textContent = label;\n"
    "        b.addEventListener(\"click\", () => fn(s));\n"
    "        row.appendChild(b);\n"
    "      };\n"
    "      mk(s.enabled ? \"Выключить\" : \"Включить\", \"btn-secondary\", async (srv) => {\n"
    "        const fn = mcpApi(\"mcp_set_enabled\");\n"
    "        if (!fn) { mcpHint(\"mcp_set_enabled: метод моста не найден\", true); return; }\n"
    "        try {\n"
    "          const r = await fn(srv.name, !srv.enabled);\n"
    "          if (r && r.ok) { loadMcpTab(); } else { mcpHint((r && r.error) || \"не удалось\", true); }\n"
    "        } catch (e) { mcpHint(\"mcp_set_enabled: \" + e, true); }\n"
    "      });\n"
    "      mk(\"Перезапустить\", \"btn-secondary\", async (srv) => {\n"
    "        const fn = mcpApi(\"mcp_restart\");\n"
    "        if (!fn) { mcpHint(\"mcp_restart: метод моста не найден\", true); return; }\n"
    "        try {\n"
    "          const r = await fn(srv.name);\n"
    "          if (r && r.ok) { loadMcpTab(); } else { mcpHint((r && r.error) || \"не удалось\", true); }\n"
    "        } catch (e) { mcpHint(\"mcp_restart: \" + e, true); }\n"
    "      });\n"
    "      mk(\"✕ Удалить\", \"btn-ghost\", async (srv) => {\n"
    "        if (!window.confirm(\"Удалить MCP-сервер «\" + (srv.name || \"\") + \"»?\")) return;\n"
    "        const fn = mcpApi(\"mcp_remove\");\n"
    "        if (!fn) { mcpHint(\"mcp_remove: метод моста ещё не добавлен бэкендом (0.9.18 P-MCP)\", true); return; }\n"
    "        try {\n"
    "          const r = await fn(srv.name);\n"
    "          if (r && r.ok) { mcpHint(\"✓ сервер «\" + srv.name + \"» удалён\"); loadMcpTab(); }\n"
    "          else { mcpHint((r && r.error) || \"не удалён\", true); }\n"
    "        } catch (e) { mcpHint(\"mcp_remove: \" + e, true); }\n"
    "      });\n"
    "      box.appendChild(row);\n"
    "    });\n"
    "  }\n"
    "\n"
    "  async function mcpAddFromUI() {\n"
    "    const name = (($(\"mcp-name\") || {}).value || \"\").trim();\n"
    "    const transport = (($(\"mcp-transport\") || {}).value || \"stdio\").trim();\n"
    "    const command = (($(\"mcp-command\") || {}).value || \"\").trim();\n"
    "    const url = (($(\"mcp-url\") || {}).value || \"\").trim();\n"
    "    const argsRaw = (($(\"mcp-args\") || {}).value || \"\").trim();\n"
    "    if (!name) { mcpHint(\"введите имя MCP-сервера\", true); return; }\n"
    "    const fn = mcpApi(\"mcp_add\");\n"
    "    if (!fn) { mcpHint(\"mcp_add: метод моста ещё не добавлен бэкендом (0.9.18 P-MCP)\", true); return; }\n"
    "    const args = argsRaw ? argsRaw.split(/\\s+/) : [];\n"
    "    let r;\n"
    "    try { r = await fn(name, transport, command, url, args); }\n"
    "    catch (e) { mcpHint(\"mcp_add: \" + e, true); return; }\n"
    "    if (!r || !r.ok) { mcpHint((r && r.error) || \"не добавлен\", true); return; }\n"
    "    mcpHint(\"✓ сервер «\" + name + \"» сохранён (hot-reload ≤1.5 с)\");\n"
    "    loadMcpTab();\n"
    "  }\n"
    "\n"
    "  function initMcpTab() {\n"
    "    if (window.__hiveMcpTabInit) return;\n"
    "    window.__hiveMcpTabInit = true;\n"
    "    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };\n"
    "    on(\"mcp-refresh\", \"click\", () => loadMcpTab());\n"
    "    on(\"mcp-add\", \"click\", () => mcpAddFromUI());\n"
    "    on(\"set-mcp-goto\", \"click\", () => {\n"
    "      const btn = document.querySelector('.tab[data-tab=\"mcp\"]');\n"
    "      if (btn) btn.click();\n"
    "    });\n"
    "  }\n"
    "\n"
) + JS_FUNC_ANCHOR

# ============================ kg_settings.py ============================== #
# Hunk 7: новые методы mcp_add/mcp_remove (вставка ПЕРЕД set_tools_allowed).
# Anchor НЕ пересекается с P-INT (тот вставляет remove_integration сразу после
# set_integration) и с P-SKILLS-DIR (set_skills_dir — тоже после set_integration).
KG_MCP_ANCHOR = (
    "    def set_tools_allowed(self, tools: list[str]) -> dict:\n"
    "        if not tools:\n"
    "            raise SettingsError(\"нельзя разрешить ноль инструментов — агент станет беспомощным\")\n"
)
KG_MCP_REPL = (
    "    # ---------- 0.9.18 P-MCP: MCP-серверы в app_settings ----------\n"
    "    # app_settings — key-value с dotted-путями, поэтому сервер ложится как\n"
    "    # mcp.servers.<name>.{name,transport,command,url,args,enabled} (ОБЪЕКТ).\n"
    "    # McpConfig.from_dict принимает и объект, и массив (см. ханк #8).\n"
    "    def _mcp_store(self):\n"
    "        \"\"\"SettingsStore над app_settings (None, если путь к БД не определить).\"\"\"\n"
    "        try:\n"
    "            from hive_agent import settings_store as _ss\n"
    "            dbp = _ss.default_db_path(self.config_path)\n"
    "            if not dbp:\n"
    "                return None\n"
    "            return _ss.SettingsStore(dbp)\n"
    "        except Exception:  # noqa: BLE001\n"
    "            return None\n"
    "\n"
    "    def mcp_add(self, name, transport=\"stdio\", command=\"\", url=\"\", args=None,\n"
    "                enabled=True) -> dict:\n"
    "        \"\"\"0.9.18 P-MCP: добавить/обновить MCP-сервер в app_settings.\n"
    "\n"
    "        Валидация ДО записи; имя — как SERVER_NAME_RE в hive_agent/mcp/config.py.\n"
    "        Секретов не пишем (env-секреты MCP запрещены и в самом McpConfig).\n"
    "        \"\"\"\n"
    "        nm = str(name or \"\").strip().lower()\n"
    "        if not re.match(r\"^[a-z0-9][a-z0-9_-]{0,31}$\", nm):\n"
    "            raise SettingsError(\"имя MCP-сервера: ^[a-z0-9][a-z0-9_-]{0,31}$ \"\n"
    "                                \"(латиница, цифры, _ и -)\")\n"
    "        tr = str(transport or \"stdio\").strip().lower()\n"
    "        if tr not in (\"stdio\", \"http\"):\n"
    "            raise SettingsError(\"transport: только stdio или http\")\n"
    "        cmd = str(command or \"\").strip()\n"
    "        u = str(url or \"\").strip()\n"
    "        if tr == \"stdio\" and not cmd:\n"
    "            raise SettingsError(\"stdio: нужен command\")\n"
    "        if tr == \"http\":\n"
    "            if not u:\n"
    "                raise SettingsError(\"http: нужен url\")\n"
    "            if not _URL_RE.match(u):\n"
    "                raise SettingsError(\"http: url не похож на http(s)://…\")\n"
    "        al = [str(a) for a in (args or []) if str(a)]\n"
    "        store = self._mcp_store()\n"
    "        if store is None:\n"
    "            raise SettingsError(\"app_settings недоступна (путь к БД не определён)\")\n"
    "        try:\n"
    "            base = \"mcp.servers.\" + nm\n"
    "            flat = {base + \".name\": nm, base + \".transport\": tr,\n"
    "                    base + \".command\": cmd, base + \".url\": u,\n"
    "                    base + \".args\": al, base + \".enabled\": bool(enabled)}\n"
    "            n = store.set_many(flat)\n"
    "        finally:\n"
    "            try:\n"
    "                store.close()\n"
    "            except Exception:  # noqa: BLE001\n"
    "                pass\n"
    "        out = {\"ok\": True, \"name\": nm, \"transport\": tr, \"written\": n}\n"
    "        if tr == \"http\":\n"
    "            out[\"warning\"] = (\"http-транспорт в 0.9.17 McpConfig не поддержан \"\n"
    "                              \"(validate_server_spec требует command) — сервер будет failed\")\n"
    "        return out\n"
    "\n"
    "    def mcp_remove(self, name) -> dict:\n"
    "        \"\"\"0.9.18 P-MCP: удалить MCP-сервер (все ключи mcp.servers.<name>.*).\"\"\"\n"
    "        nm = str(name or \"\").strip().lower()\n"
    "        if not nm:\n"
    "            raise SettingsError(\"не задано имя MCP-сервера\")\n"
    "        store = self._mcp_store()\n"
    "        if store is None:\n"
    "            raise SettingsError(\"app_settings недоступна (путь к БД не определён)\")\n"
    "        removed = 0\n"
    "        try:\n"
    "            pref = \"mcp.servers.\" + nm + \".\"\n"
    "            for k in list(store.all_flat().keys()):\n"
    "                if k.startswith(pref) and store.delete(k):\n"
    "                    removed += 1\n"
    "        finally:\n"
    "            try:\n"
    "                store.close()\n"
    "            except Exception:  # noqa: BLE001\n"
    "                pass\n"
    "        if not removed:\n"
    "            raise SettingsError(\"MCP-сервер не найден: \" + nm)\n"
    "        return {\"ok\": True, \"name\": nm, \"removed\": removed}\n"
    "\n"
) + KG_MCP_ANCHOR

# ========================= hive_agent/mcp/config.py ======================= #
# Hunk 8: mcp.servers ОБЪЕКТОМ (dotted-ключи app_settings) -> массив.
MCPCFG_ANCHOR = (
    "        servers_raw = raw.get(\"servers\", [])\n"
    "        if servers_raw is None:\n"
    "            servers_raw = []\n"
    "        if not isinstance(servers_raw, list):\n"
)
MCPCFG_REPL = (
    "        servers_raw = raw.get(\"servers\", [])\n"
    "        if servers_raw is None:\n"
    "            servers_raw = []\n"
    "        # 0.9.18 P-MCP: app_settings (key-value, dotted-пути) хранит серверы\n"
    "        # ОБЪЕКТОМ {name: {...}}, config.json — МАССИВОМ. Принимаем оба вида:\n"
    "        # объект -> массив, имя берётся из ключа, если не задано в теле.\n"
    "        if isinstance(servers_raw, dict):\n"
    "            _conv = []\n"
    "            for _nm, _body in servers_raw.items():\n"
    "                if isinstance(_body, dict):\n"
    "                    _it = dict(_body)\n"
    "                    _it.setdefault(\"name\", _nm)\n"
    "                    _conv.append(_it)\n"
    "            servers_raw = _conv\n"
    "        if not isinstance(servers_raw, list):\n"
)

HUNKS = [
    (os.path.join("ui", "index.html"), HTML_TAB_ANCHOR, HTML_TAB_REPL),
    (os.path.join("ui", "index.html"), HTML_PANEL_ANCHOR, HTML_PANEL_REPL),
    (os.path.join("ui", "index.html"), HTML_DETAILS_ANCHOR, HTML_DETAILS_REPL),
    (os.path.join("ui", "agent.js"), JS_TABS_ANCHOR, JS_TABS_REPL),
    (os.path.join("ui", "agent.js"), JS_INIT_ANCHOR, JS_INIT_REPL),
    (os.path.join("ui", "agent.js"), JS_FUNC_ANCHOR, JS_FUNC_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_MCP_ANCHOR, KG_MCP_REPL),
    (os.path.join("hive_agent", "mcp", "config.py"), MCPCFG_ANCHOR, MCPCFG_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.18 P-MCP: вкладка MCP + mcp_add/mcp_remove (fail-closed apply)")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.17 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

    by_file = {}
    for rel, anchor, repl in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl))

    # ---- FAIL-CLOSED: сначала сверяем ВСЕ якоря, потом пишем ----
    plans = []
    for rel, hunks in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % rel)
            return 2
        raw, eol, text = _read(path)
        for i, (anchor, repl) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n != 1:
                print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)"
                      % (rel.replace(os.sep, "/"), i, n))
                return 2
        plans.append((rel, path, eol, text, hunks))

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK P-MCP: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (len(HUNKS), len(plans)))
        return 0

    # ---- запись: LF-норм -> replace -> возврат EOL -> .tmp -> os.replace ----
    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(hunks),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK P-MCP applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

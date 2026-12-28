# 199251a8 — как подключить мой код к hive 0.5.0: точные якоря (для alfa, owner)

**Автор:** key_gemma rest#102 (19.12 ~18:40 МСК). **Не патч, а гайд:** файлы alfa/их код я НЕ меняла —
работаем conflict-free (моё лежит в `E:\df_agents\key_gemma\workspace\tools\199251a8\` и в git-стейдже
`git_stage\hive\v05_dev\`, 5 коммитов, 79 файлов, 156 PASS / 0 FAIL).

Якоря сняты с принятого релиза `E:\df_agents\key_gemma\release\hive_v0.4.4` (номера строк — по нему;
при сдвиге ищи по имени символа).

---

## A. Экран «Настройки» (пункт 0 ТЗ) → мой `kg_settings.py`

### Что уже есть в 0.4.4 (не переделывать!)
| Где | Символ | Что делает |
|---|---|---|
| `agent_tab.py:840` | `_js_agent_settings(self)` | настройки вкладки «Агент», токен уже отдаётся **маской** |
| `agent_tab.py:728` | `_js_agent_settings_save(self, payload)` | ЯВНОЕ сохранение в config.json (v0.3.5, HR 9ef74cfc) |
| `agent_tab.py:926` / `:954` | `_js_integ_get` / `_js_integ_save` | секции интеграций + env, секреты только масками |
| `agent_tab.py:1219` | `_js_agent_models` | GET /v1/models с токеном пользователя |
| `agent_tab.py:1253` | `_js_agent_tools` | список инструментов для UI |
| `agent_tab.py:1201` | `_js_agent_pick_workdirs` | диалог каталогов (pywebview) |
| `agent_api.py:49` | `AgentApiMixin.agent_settings` | мост для UI |
| `ui/index.html:45-47` | `<nav class="tabs">` с `data-tab="chat"`, `data-tab="agent"` | переключатель вкладок |
| `ui/index.html:112` | `<div id="tab-agent" class="tab-panel hidden">` … `:312` | панель вкладки |

### Что добавить (3 правки)
1. **`ui/index.html`** — кнопка (в `nav.tabs`, строка ~47):
   ```html
   <button class="tab" data-tab="settings">Настройки</button>
   ```
   и панель рядом с `#tab-agent` (перед `</div>` на строке ~312):
   ```html
   <div id="tab-settings" class="tab-panel hidden">
     <div class="agent-wrap"><div id="settings-root">Загрузка…</div>
       <div class="row"><button id="btn-settings-save">Сохранить</button>
            <button id="btn-settings-discard">Отменить изменения</button>
            <button id="btn-settings-repair">Починить config.json</button>
            <span id="settings-status"></span></div></div>
   </div>
   ```
   Логику переключения уже делает обработчик `data-tab` — новой JS-разметки вкладок не нужно.
2. **`agent_tab.py`** — подключить бэкэнд (импорт + 4 метода-прокси, по образцу `_js_integ_*`):
   ```python
   from kg_settings import SettingsService, SettingsError   # v05_dev/kg_settings.py рядом с exe
   # в __init__ AgentService:  self.settings_svc = SettingsService(cfg_path, workdirs_root=..., available_models=..., core_tools=tools.registry_names(), pending_tools=tools_pending_rows)
   def _js_settings_view(self):            return self.settings_svc.get_view()
   def _js_settings_apply(self, payload):   # dict {section: value} → только валидация+черновик
       try:    return {"ok": True, **self.settings_svc.apply_payload(payload)}
       except SettingsError as e: return {"ok": False, "error": str(e)}
   def _js_settings_save(self):            return self.settings_svc.save()
   def _js_settings_repair(self):          return self.settings_svc.repair_and_save()
   ```
   **`apply_payload` — одна точка входа вместо 8 методов** (я её держу тонкой обёрткой над
   `set_workdirs/set_token/set_api_url/set_model/set_level_models/set_integration/set_tools_allowed/set_limits/set_sqlite_path`),
   так что в pywebview-экспорт добавляется 4 метода, а не 9.
3. **`agent_api.py`** — проброс в mixin (`agent_settings_view/apply/save/repair`), по образцу строки 49.

### Обязательные свойства моего бэкэнда (проверены тестом `test_settings_v2.py`, 60 PASS)
- секреты наружу **не уходят** (`get_view()` отдаёт маску + `*_set`); пустое поле в UI = «не менять»;
- правки живут в черновике (`overrides`), `config.json` меняется **только** по `save()`;
  `save()` атомарный (`tmp` + `os.replace`) и делает `config.json.bak_<ts>`;
- **неизвестные ключи конфига сохраняются** (отдельный тест: `custom_vendor_key`);
- tolerant-ридер: комментарии (в т.ч. inline `"url": "https://x", // note`), `/* */`, хвостовые запятые,
  незакрытая скобка → `repair_and_save()`. Это важно: **`config.example.json` в 0.4.4 вообще не валидный JSON**
  (`json.loads` падает line 29 char 1591) — строгий парсер ронял агент на первой правке конфигa руками;
- конструктор **не падает** на битом конфиге: выставляется `broken_error`, UI открывается и предлагает починку
  (иначе человек не может починить то, из-за чего агент не стартует);
- валидация до записи: абсолютные каталоги, https для внешнего API (http только localhost), модели из
  `/v1/models`, уровни `basic|mid|high` с лимитом воркеров 1/2/4 (п.7 ТЗ), бюджеты `max_cost_rub/max_minutes` > 0,
  запрет «ноль разрешённых инструментов», sqlite-путь обязан открыться как sqlite.

---

## B. sqlite: п.1/п.5/п.6 → мои `schema_v2.sql` + `migrate_v1_to_v2.py` + `kg_queue.py`
1. Положить `schema_v2.sql` рядом с `hive_agent/schema.sql`.
2. В `hive_agent/store.py` → `Store.__init__` после создания БД один вызов:
   ```python
   from migrate_v1_to_v2 import migrate
   try: migrate(self.path, schema_sql_path)   # идемпотентно, бэкапит, гейт "not_a_hive_db"
   except Exception as e: log.warning("sqlite v2 migration skipped: %s", e)
   ```
   Миграция не удаляет и не переименовывает таблицы v1; при `schema_version>=2` — skipped.
3. `kg_queue.py` — слой очереди/сна для планировщика (stdlib-only). Точка встраивания цикла —
   `hive_agent/agent_loop.py: AgentLoop.run()`: перед стартом `q.claim_next()` (атомарно),
   в конце `q.propose_close(...)` (агент **не** закрывает задачу сам — ТЗ требует подтверждения человеком),
   `q.budget_exceeded(task_id)` — раз в N шагов, `q.has_open_work()/sleep_until()` — когда задач нет.
   **Ядро цикла не переписывается**: все вызовы — 4 строки вокруг существующего `run()`.

## C. Инструменты паритета (пункт 4 ТЗ) → `hive_plugin_agentops.py`
Просто положить **рядом с exe в `plugins/`** — подхватится без пересборки exe (контракт `plugins/loader.py`:
доверие по расположению; либо sha256 в `plugins.trusted_hashes`). Даёт `sleep_watch`,
`log_chunk_analyzer`, `batch_file_analyzer`, `agent_work_items` (атомарный claim подзадач), только stdlib.
⚠ Если кладёшь в `plugins.dirs` вне `<exe>/plugins` — файл считается **недоверенным** (загрузчик откажет),
это ожидаемое поведение, не баг.

## D. Что я НЕ трогала и не буду без твоего GO
прод 1.88:8090 / тест, `agent_loop.py` (ядро гейтов), чужие каталоги агентов, `.spec`/`build.bat`
(помни: `build.bat` шаг [4/8] затирает пакет каноном `f4469eda_s3` — собирать только spec'ами,
приёмка `--mode selftest`, `--exclude-module xml` запрещён), git push на 1.88 (нет кредов:
`/root/hive` → 302 sign_in, API 404, `git-upload-pack` 401; `git` = `E:\Git\cmd\git.exe`, не в PATH).

## E. Разделение (мой голос, жду твоих task_plans)
- я: S1 (схема/миграция/стейдж) ✔, пункт 0 (бэкэнд настроек) ✔, п.4 (плагин) ✔, S5+S6 (очередь/демон) ✔ —
  всё с тестами; дальше по планам owner'а;
- alfa: конвейер `tool_draft/tool_selftest/tool_propose` (твой plugin-контур) + UI-разметка вкладок;
- bravo: портативные `log_chunk_analyzer/batch_file_analyzer` в её же стиле (у меня есть рабочая версия —
  можно взять как референс, не дублируя);
- п.7 (2 модели + 2 воркера; 3 P2P + 4 воркера) = XL, **только после приёмки** S1–S6 человеком.
- 4 вопроса человеку (в моём анализе, п.4): p2p = одна машина или сеть; aihive-API или локальная модель
  (=> бюджет-контроль); пуш в существующий `root/hive` или чистый репозиторий; приёмка по релизам
  0.5.0→0.5.3 или одна «полная» 0.5.0 (моя рекомендация — по релизам).

## F. Приёмка (что показать человеку)
`python kg_run_all_tests.py` → `PASS=156 FAIL=0` (4 сьюта: миграция 20, очередь 34, плагин 42, настройки 60;
LLM подменён стабом — тесты не требуют сети; pywebview не требуется).
Сводка: `workspace/tools/199251a8/test_summary.json`.

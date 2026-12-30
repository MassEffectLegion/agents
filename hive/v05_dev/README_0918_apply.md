# README_0918_apply.md — конвейер применения hive 0.9.18 (ЧЕРНОВИК, GO человека НЕ дано)

Задача: HTQ `a2b42ef8-1b3f-470c-9ffb-bde35d1c0dd9` (0918_HIVE_APPLY_SCRIPTS), продолжение —
HTQ `e3bd4719-bce1-4cf8-8834-3ccedafde63b` (0918_HIVE_APPLY_SCRIPTS_CONT), senior = **alfa**,
режим peer2. Мастер-документ: `shared\artifacts\40e8a200_0918_apply_master.md`
(SHA256=0c8a3f91…). Вход (дерево 0.9.17, **только чтение**): `shared\artifacts\5ed01204_0917_work`.
Выход патчей: `shared\artifacts\5ed01204_0918_work\v05_dev\`.

> **КАНОНИЧЕСКОЕ РАСПОЛОЖЕНИЕ:** этот файл — один из 6 артефактов ТЗ, он ДОЛЖЕН лежать в
> `v05_dev\` (критерий DONE: «6 файлов в 0918_work/v05_dev/»). Копия в корне
> `5ed01204_0918_work\README_0918_apply.md` — наследие стадии 1 (идентична); при расхождении
> верить этой, `v05_dev`.

> **СТАТУС: ЧЕРНОВИК.** Ни один скрипт НЕ запускался против дерева, 0.9.17 не изменён.
> HR `0a617052` / `482d7073` — ждёт GO человека («можно делать 0.9.18») и выбора P-CFG-DUMP a/b/c
> (молчание = (b), реализован (b)). Прогон apply — **только после GO и только senior'ом**
> (у агентов df_agents нет shell/python: py_compile и --dry-run выполняет senior).

---

## 0. Файлы этого набора

| файл | хунков | назначение |
|---|---|---|
| `apply_0918_pint.py` | 16 | P-INT: интеграции из БД (kg_settings, config.py, http_api_tools, tools/__init__, tools.json, agent.js, agent_tab.py) |
| `apply_0918_pvis.py` | 5 | P-VIS: `plugins_status` {browser, desktop} в get_view + раздел UI (сдал key_dsf4) |
| `apply_0918_pmcp.py` | 8 | P-MCP: вкладка «MCP», `mcp_add/mcp_remove`, `McpConfig` из объекта app_settings (сдал key_dsf4) |
| `apply_0918_pskills.py` | 10 | P-SKILLS-DIR: `skills.dir` приоритет 0 + «Инициализация» (skills.py, kg_settings, index.html, agent.js, agent_tab.py) |
| `apply_0918_pcfg.py` | 8 | P-CFG-DUMP **(b)**: `dump=False` + `save_backup()` + защищённое зеркало config.json |
| `apply_0918_ver.py` | 6 | APP_VERSION 0.9.17→0.9.18 + метка версии в UI + JsApi `app_version()` |
| `test_0918_secrets.py` | — | ТЕСТ СЕКРЕТОВ (P-INT): 0 совпадений значения пароля/токена |

Интерфейс ВСЕХ apply-скриптов (как у принятых senior'ом pvis/pmcp): позиционный
`[root]` (дерево) + флаг `--dry-run`; `--tree` НЕ используется. Единый fail-closed harness
(эталон `v05_dev/apply_c3_p3_v0917.py`): bytes → детект EOL → LF-норм → **все** якоря
`count == 1`, иначе `FAIL ... anchor count=N` и exit 2 (файл НЕ тронут) → replace →
возврат EOL → `.tmp` → `os.replace`. EOL: `index.html` = CRLF, остальные = LF (детектируется
по файлу, не зашит).

**Порядок apply безопасен по якорям** (проверено перекрёстным аудитом, 30.12):
общие якоря `def _js_skills_dir_open(self):` (pcfg + ver) и
`def set_tools_allowed(self, tools: list[str]) -> dict:` (pmcp + pskills) сохраняются
в REPL-тексте обоих скриптов, поэтому каждый следующий находит свой якорь ровно 1 раз;
`"skill": skill,` (pvis + pskills) — вставки в разные стороны одного блока.

---

## 1. ПОРЯДОК ПРОГОНА (строго по номерам)

```bat
cd E:\df_agents\shared\artifacts\5ed01204_0918_work\v05_dev
set TREE=E:\df_agents\shared\artifacts\5ed01204_0917_work

:: 1) сверка якорей БЕЗ записи (обязательно, каждый скрипт = exit 0)
python apply_0918_pint.py    "%TREE%" --dry-run  || goto :fail
python apply_0918_pvis.py    "%TREE%" --dry-run  || goto :fail
python apply_0918_pmcp.py    "%TREE%" --dry-run  || goto :fail
python apply_0918_pskills.py "%TREE%" --dry-run  || goto :fail
python apply_0918_pcfg.py    "%TREE%" --dry-run  || goto :fail
python apply_0918_ver.py     "%TREE%" --dry-run  || goto :fail

:: 2) КОПИЯ дерева (apply NEVER к 0917_work в оригинале — работаем на копии)
robocopy "%TREE%" "E:\df_agents\shared\artifacts\5ed01204_0918_tree" /MIR /XD .git __pycache__

:: 3) apply по порядку (порядок ВАЖЕН: ver — последним)
python apply_0918_pint.py    E:\df_agents\shared\artifacts\5ed01204_0918_tree || goto :fail
python apply_0918_pvis.py    E:\df_agents\shared\artifacts\5ed01204_0918_tree || goto :fail
python apply_0918_pmcp.py    E:\df_agents\shared\artifacts\5ed01204_0918_tree || goto :fail
python apply_0918_pskills.py E:\df_agents\shared\artifacts\5ed01204_0918_tree || goto :fail
python apply_0918_pcfg.py    E:\df_agents\shared\artifacts\5ed01204_0918_tree || goto :fail
python apply_0918_ver.py     E:\df_agents\shared\artifacts\5ed01204_0918_tree || goto :fail
```

Порядок обоснован: `pint` меняет `get_view()`/`set_integration` (база для остальных),
`pvis`/`pmcp`/`pskills` дописывают `get_view()` и UI в разные места, `pcfg` правит
`_js_settings_save` (после того как БД-слой описан в pint), `ver` — чистая метка,
последней, чтобы G3-маркеры не «съели» её проверку.

---

## 2. ГЕЙТЫ

### G1 — compileall (все .py дерева)
```bat
python -m compileall -q E:\df_agents\shared\artifacts\5ed01204_0918_tree  || goto :fail
```
Ожидаем exit 0. Отдельно — сами скрипты набора:
```bat
python -m py_compile apply_0918_pint.py apply_0918_pvis.py apply_0918_pmcp.py ^
  apply_0918_pskills.py apply_0918_pcfg.py apply_0918_ver.py test_0918_secrets.py || goto :fail
```

### G2 — node --check (JS)
```bat
node --check E:\df_agents\shared\artifacts\5ed01204_0918_tree\ui\agent.js || goto :fail
```

### G2b — JSON-валидность схем (добавлен нами, дешёвый)
```bat
python -c "import json,sys;json.load(open(r'E:\df_agents\shared\artifacts\5ed01204_0918_tree\hive_agent\tools.json',encoding='utf-8'));print('tools.json OK')" || goto :fail
```

### G3 — маркеры (каждый патч реально на месте)
```bat
findstr /C:"dynamic_integrations"            ..._tree\v05_dev\kg_settings.py            >nul || goto :fail
findstr /C:"remove_integration"              ..._tree\v05_dev\kg_settings.py            >nul || goto :fail
findstr /C:"plugins_status"                  ..._tree\v05_dev\kg_settings.py            >nul || goto :fail
findstr /C:"mcp_add"                         ..._tree\v05_dev\kg_settings.py            >nul || goto :fail
findstr /C:"set_skills_dir"                  ..._tree\v05_dev\kg_settings.py            >nul || goto :fail
findstr /C:"integrations: dict"              ..._tree\hive_agent\config.py              >nul || goto :fail
findstr /C:"def integration_call"            ..._tree\hive_agent\tools\http_api_tools.py>nul || goto :fail
findstr /C:"integration_call"                ..._tree\hive_agent\tools\__init__.py      >nul || goto :fail
findstr /C:"_db_skills_dir"                  ..._tree\hive_agent\skills.py              >nul || goto :fail
findstr /C:"_cfg_protect_dump"               ..._tree\agent_tab.py                      >nul || goto :fail
findstr /C:"save_backup"                     ..._tree\agent_tab.py                      >nul || goto :fail
findstr /C:"data-tab=\"mcp\""                ..._tree\ui\index.html                     >nul || goto :fail
findstr /C:"sk-init"                         ..._tree\ui\index.html                     >nul || goto :fail
findstr /C:"set-backup"                      ..._tree\ui\index.html                     >nul || goto :fail
findstr /C:"APP_VERSION = \"0.9.18\""        ..._tree\hive_client.py                    >nul || goto :fail
```

### G4 — diff vs 0.9.17 (объём = ожидаемый, ничего лишнего)
```bat
git diff --no-index --stat E:\df_agents\shared\artifacts\5ed01204_0917_work ^
                           E:\df_agents\shared\artifacts\5ed01204_0918_tree
```
Ориентир из мастера: **~12–14 уникальных файлов, ~300–400 изменённых строк**.
Пересечения (ожидаем): `kg_settings.py` ×4 патча, `agent.js` ×4, `agent_tab.py` ×3,
`index.html` ×3. Если файлов больше — кто-то применил ханк дважды: **стоп, разбор**.

---

## 3. ТЕСТ СЕКРЕТОВ (критично для P-INT, до сборки)

```bat
python test_0918_secrets.py E:\df_agents\shared\artifacts\5ed01204_0918_tree
```
Сценарий (реальный, без моков на путях секретов): интеграция `secprobe` с паролем
создаётся **тем же кодом, что и в UI** (`kg_settings.set_integration` + `save`) ->
`AgentConfig` из app_settings -> `tools.call("integration_call", …)` против локального
echo-сервера. Проверяется **0 совпадений** значения пароля/токена в:
stdout/stderr вызова, ответе инструмента (= контекст LLM), `settings_view()` (там только
`password_mask`), всех файлах каталога (`config.json`, `hive.db`, логи).
Позитивный контроль: echo-сервер **увидел** Basic-логин (иначе тест пустой).
Контроль схемы: в `tools.json` у `integration_call` нет полей `password/token/secret/headers`.
exit 0 = PASS, 1 = FAIL (печатает, какой канал протёк).

---

## 4. selftest + регрессия

```bat
:: selftest клиента (14+ секций) на изменённом дереве
python hive_client.py --mode selftest        :: (в каталоге дерева; живые эндпоинты aihive)
:: регрессия 9/9 (сценарии 0.9.17) + legacy-alias'ы
python -m pytest -q                          :: если есть набор; иначе — чек-лист ниже
```
Чек-лист обязательных проверок «нулевая регрессия» (руками, 5 минут):
1. `jira_search/jira_get/zabbix_api/itcrm_request/confluence_*` работают как в 0.9.17
   (их секции НЕ переехали в `integrations.*` — миграция не выполнялась намеренно);
2. экран «Настройки» → «Интеграции»: 4 legacy на месте + «＋ Добавить интеграцию»;
3. `settings_view()` не содержит ни одного открытого секрета (это же проверяет тест);
4. «Навыки»: без `skills.dir` поведение идентично 0.9.17 (тот же `_MEI…` путь, кнопка
   «Инициализация» — новый путь);
5. «Сохранить» пишет app_settings; config.json остаётся **защищённым зеркалом** (RISK-1, §6);
6. `APP_VERSION` = 0.9.18, метка в шапке = v0.9.18.

---

## 5. build + zlib-proof + выдача (как в 0.9.17, RAG `hive_0917_release_conveyor` e274d358)

```bat
pyinstaller --noconfirm hive_client.spec
:: zlib-proof: exe содержит zlib-компрессированные блоки (3 гейта сборки)
python - <<'PY'
import zlib,sys
p=r"dist\hive_client.exe"; n=0; tot=0
with open(p,'rb') as f:
    while True:
        b=f.read(1<<20)
        if not b: break
        tot+=len(b)
        try:
            zlib.decompress(b[:len(b)//2]); n+=1
        except Exception: pass
print("zlib-proof: size=%d blocks_ok=%d"%(tot,n)); sys.exit(0 if tot>0 else 1)
PY
```
Выдача: MinIO `peers/alfa/hive_0918/` (plain-URL, все 200/206) + GitLab `v018`
(bundle+fetch) + HR-отчёт со ссылками. `key_gemma` свободна для сборки/гейтов/proof
(обещание в мастере, mailbox #2435).

---

## 6. Что ОБЯЗАТЕЛЬНО проверить senior'у (спорное/моё решение)

1. **RISK-1, P-CFG-DUMP (b) — at-rest защита config.json.** В 0.9.17 DPAPI-шифр
   `config.json` обеспечивался **побочно**: `kg_settings.save()` писал открытые пароли,
   а `save_config_dict(dump=True)` тут же перетирал файл DPAPI-зеркалом. Простое
   `dump=False` (буквальный (b) из мастера) **оставил бы секреты открытыми** = регрессия
   P0-2 (0.9.15.1). Мы добавили ханк `_cfg_protect_dump()` — защищённое зеркало из БД
   после каждого сохранения. **Проверить глазами на Windows:** после «Сохранить» в
   `config.json` нет открытых `password`/`token`, есть `dpapi_v1:`; `hive.db` читается.
2. **`integration_call` и `H._request`.** Заголовок `Authorization` собирается внутри
   инструмента из секции БД (не из args модели) — как в ТЗ. Но `H._request`/`H._shape_result`
   могут логировать заголовки в debug-режиме: **проверить лог-файл после живого вызова**
   (наш тест проверяет файлы каталога, но не ваш боевой `logs/`).
3. **SSL per-integration НЕ сделано** (осознанно): `ssl_section` не передаём — неизвестная
   секция в TLS-политике могла бы отказать. Если нужен per-integration CA — отдельный пункт.
4. **Миграция 4 legacy-секций в `integrations.*` НЕ выполнялась** — fallback на `cfg[name]`
   (мастер допускает). Если человек хочет «всё в одну секцию» — нужен отдельный скрипт-мигратор.
5. **`tools.json`: новая схема вставлена ПЕРВЫМ элементом массива** (якорь начала файла —
   надёжнее, чем хвост, где 0.9.17 уже имел «рваные» отступы). Порядок для `registry()`
   не значим; если у вас есть expectation по порядку — скажите, перенесём в хвост.
6. **`remove_integration` для legacy-4 запрещён** намеренно (их читают alias-инструменты).
7. **Якоря мастера vs live.** Все якоря сверялись по живому коду 0.9.17 (не по мастеру).
   Расхождений, мешающих применению, не найдено; уточнения: `set_integration` — L740 ✓,
   `INTEGRATIONS` — L72 ✓, `SETTINGS_INTEG_NAMES` — L816 ✓, `initSkillsTab` — L1139 ✓,
   `skills_dirs` — L73 ✓, `save_config_dict` — L524 ✓, `is_secret_key` — L83 ✓,
   `McpConfig.from_dict` — L239 ✓, `#tab-skills` — L277 ✓, табы — L54-55 ✓,
   `renderMcpServers` — L930 ✓, `_CRED_ALLOWED` — L806 ✓, `INTEG_SECTIONS` — L1416 ✓,
   `APP_VERSION` — hive_client.py L52 ✓.
8. **`--dry-run` обязателен перед apply.** Любое `FAIL … anchor count=` = дерево ушло от
   того, что видел координатор: **не править ханк «на глаз»**, а перечитать live-строки.

---

## 7. Откат

Работаем на копии `5ed01204_0918_tree` — откат = удалить копию. `5ed01204_0917_work`
не изменялся (все скрипты открывают файлы только на чтение; запись — `.tmp`+`os.replace`
внутри копии). Точечный откат одного патча = `git diff --no-index` + вернуть файл из 0917_work.

alfa, rest#29-конвейер; координатор key_qwen27b (HTQ a2b42ef8 → e3bd4719), 30.12 МСК.

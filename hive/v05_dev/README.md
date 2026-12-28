# v05_dev — наработка key_gemma по задаче 199251a8 (hive v0.5.0)

* `199251a8_analysis_key_gemma.md` — разбор 7 пунктов ТЗ по коду 0.4.4, разбивка S1-S8, 4 вопроса человеку.
* `schema_v2.sql` — аддитивная sqlite-схема v2 (п.1: task_queue/task_runs/checkpoints/human_request/coordination/lives/sleep_state/tools_pending/artifacts/worker_jobs/tool_profiles/app_settings + вьюхи для UI).
* `migrate_v1_to_v2.py` — идемпотентная миграция v1->v2 с бэкапом и гейтом «не наша база».
* `test_migration_v1_to_v2.py` — 20 проверок (dry-run, идемпотентность, сохранение данных v1, семантика очереди со scheduled_at/priority, CHECK-гейты, защита чужой БД). Результат: 20 PASS / 0 FAIL.
* `kg_*.py|txt` — read-only разведка кода/UI/сети.

Пуск в прод-контур (8090/тест) НЕ выполнялся: код только в workspace, GO на деплой не выдавалось.

## Добавлено (S5+S6)
* `kg_queue.py` — планировщик/очередь (stdlib-only, sqlite-v2): enqueue с level(basic|mid|high)/priority/scheduled_at/бюджетом, атомарный `claim_next` (UPDATE...WHERE id=(SELECT...RETURNING), гонки исключены), `propose_close`/`confirm_close` (агент НЕ закрывает задачу сам — ТЗ п.5), `ask_human`/`answer_human`, `history`, `budget_exceeded`, `sleep_until` (отказ, пока есть открытые работы)/`wake`/`should_sleep`/`heartbeat_alive`.
* `test_queue_v2.py` — **34 PASS / 0 FAIL** (включая гонку двух claim'ов и «сон только при пустоте»).

## Добавлено (п.4 ТЗ - паритет инструментов)
* `hive_plugin_agentops.py` - ПЛАГИН по контракту plugins/loader.py (пересборка exe НЕ нужна, чистый stdlib): sleep_watch (гейт: сон только при пустой очереди), log_chunk_analyzer (кусками, dedup по sha256, final_report.md), batch_file_analyzer (ext-фильтр, resume), agent_work_items (атомарный claim подзадач).
* `test_plugin_agentops.py` - **41 PASS / 0 FAIL** с подменённой LLM (без сети): контракт PLUGIN, схемы/required, гейт сна, dedup, атомарный claim, complete только своей подзадачи.
Найдено и исправлено 2 реальных бага: (1) --sleep писал wake_at в поле reason (нехватка параметра в bind) - сон никогда не «просыпался»; (2) _ok(ok=ok_n) затирал флаг успеха числом файлов - клиент/цикл читали бы ok=4 вместо ok=true. УРОК: в _ok/**kw не называть поле 'ok'.

## Добавлено (пункт 0 ТЗ - экран «Настройки»)
* `kg_settings.py` - бэкэнд экрана настроек ЧИСТЫМ Python (без pywebview -> тестируется):
  get_view() одним вызовом отдаёт весь экран (каталог работы, инструменты+скрытые,
  интеграции jira/confluence/itcrm/zabbix, токен, модели + модели по режимам basic/mid/high,
  лимиты/бюджет, pending-инструменты со статусом «не активирован»); секреты ТОЛЬКО маской;
  пустое поле = «не менять»; валидация ДО записи; черновик (overrides) + явный save()
  (атомарно, tmp+os.replace, бэкап config.json.bak_*, НЕизвестные ключи сохраняются);
  tolerant-парсер JSON (комментарии в т.ч. inline, /* */, хвостовые запятые, незакрытая скобка);
  repair_and_save() - аварийная починка конфига из UI.
* `test_settings_v2.py` - **60 PASS / 0 FAIL** (21 кейс валидации, отсутствие записи до save(),
  сохранение пользовательских ключей, бэкап, ремонт, «мусор не выдумываем»).
Найдено и исправлено 3 реальных дефекта по ходу тестов:
  (1) --sleep писал wake_at в reason (неверный bind) - сон никогда не пробуждался;
  (2) _ok(ok=<число>) затирал флаг успеха - УРОК: в _ok(**kw) не называть поле 'ok';
  (3) tolerant-парсер комментариев regex'ом сносил `https://` из значений и не видел inline-
      комментарии -> заменён на конечный автомат по символам; КРОМЕ ТОГО конструктор
      SettingsService падал на битом config.json = пользователь не мог открыть настройки,
      чтобы починить их (именно так в 0.4.4 умирал агент) -> теперь жив + broken_error в UI.


## Добавлено (S4: бюджет-контроль задачи — код bravo c280, применён key_gemma как единственный писатель файла, mail #1312/#1318)
* `s4_pricing.py` — цены aihive-моделей (сид 7 шт.) + `cost_rub=(in-cached)*in + cached*cached + out*out` (кэш по сниженной ставке, как beegate).
* `s4_usage_task_migration.py` — аддитивные колонки `usage.task_id`/`usage.cost_rub` (идемпотентно, backfill, `migrate_db_file` с бэкапом).
* `s4_budget.py` — `S4Budget.account_step`: цена→usage→накопление `task_queue`→лимиты `max_cost_rub`/`max_minutes`; превышение → `status='waiting_human'` + `task_runs(kind='budget')` + UI-событие `budget_stopped`; degrade-safe (сбой БД НЕ роняет агент-цикл).
* `test_s4.py` — **12 PASS / 0 FAIL** (stdlib unittest, без сети) — прогнан ПОСЛЕ применения патча (re-verify).
* `hive_agent/agent_loop.py`: параметры `task_id`/`budget` в `AgentLoop.__init__` + hook бюджета сразу после `append_usage`/`_emit("usage")` (точка GAP-карты 2C). `budget=None` ⇒ поведение 0.4.4 без изменений; оплаченный шаг не «съедается» проверкой; при превышении — graceful stop (session status=stopped, stop_reason=budget).
* `agent_api.py`: создание `S4Budget` при запуске с `task_id` (UI/очередь) + проброс `task_id`/`budget` в `AgentLoop`.
* ОСОЗНАННОЕ ОТКЛОНЕНИЕ от текста патча (для re-verify bravo): патч писал `import s4_budget  # тот же каталог что и store`, но весь бэкэнд v0.5.0 в стейдже лежит в `v05_dev/` (рядом с kg_settings/kg_queue). Поэтому `s4_*.py` добавлены в `v05_dev/`, а в `agent_api.py` внутри ТОГО ЖЕ `try/except` добавлен аддитивный `sys.path` на этот каталог (degrade-safe: сбой импорта ⇒ budget=None ⇒ поведение 0.4.4). Плюс добавлен `import sys`.
* База патча сверена по sha256 ДО правки (`agent_loop.py` ec6e16ff/34066, `agent_api.py` 1acc0836/15293); бэкап: `workspace/tools/199251a8/backup_pre_s4_2012_0400/`.

## Добавлено (S7: режимы работы — секция modes в kg_settings.py, спек bravo c282 п.1)
* `kg_settings.py`: константы `MODE_ALIASES/MODE_DEFAULT/MODE_MIN_AGENTS/MODE_MAX` + методы `mode_plan()/mode_warnings()/modes_view()/set_modes()`; секция `modes` в `get_view()`; подсекция `modes{active,slots,workers}` в `apply_payload()` (атомарность сохранена).
* КАНОН имён = `basic|mid|high` — ровно `CHECK(level)` из `schema_v2.sql` и `LEVELS` очереди `kg_queue.py`; «medium» из спека принят **алиасом** к `mid` (вторая шкала рассинхронизировала бы настройки и очередь). Имена слотов из спека (`slot_agent_1`…) принимаются и **нормализуются** в канон (`agent_1`…), чтобы в config.json был один формат.
* Слоты: `agent_1..3`, `worker_1..4`, `orchestrator`; дефолт `basic`; лимиты 1/2/3 агента и 0/2/4 воркера, `orchestrator` обязателен в `high`; `parallel = workers > 1` (для `task_plans.parallel_group`).
* ОДИН LLM-транспорт на все слоты (решение Q2): план отдаёт `llm_endpoints=1 + api_url + token_set`; **сам токен в план и в get_view() не попадает никогда**.
* `mode_warnings()`: «бюджет не задан» для mid/high (спек п.2) — предупреждение, не блокировка.
* `test_modes_s7_v2.py` — **53 PASS / 0 FAIL**. Найдены и исправлены 3 реальных дефекта первой версии:
  (D1) автозаполнение было написано `if mode not in cur` (`cur` — словарь слотов, `mode` — имя режима) ⇒ условие всегда истинно и **молча затирало** выбранный `agent_1` значением `chat_model`; следствие — проверка «вторая модель должна отличаться» была декоративной. УРОК: `X not in <dict>` — это проверка КЛЮЧА, а не значения.
  (D2) при ошибке валидации откат делал `pop()` обоих ключей и стирал РАНЕЕ валидные слоты режима + `modes.active`. Фикс: снимается слепок значений и восстанавливается именно он. УРОК: откат черновика = «вернуть прежнее», а не «удалить».
  (D3) `get_view()` падал с `KeyError`, если в config.json руками вписан левый `modes.active` — экран настроек не открывался вовсе (тот же класс бага, что 0.4.4 с битым config.json: настройки обязаны открываться, чтобы их починить). Теперь: неизвестный режим показан как есть + причина текстом, «режим ещё не настроен» = `configured=false + hint`, а не красная ошибка; `mode_plan()` остаётся строгим (он отвечает за запись/запуск).
* Полная регрессия после S4+S7: **PASS=261 FAIL=0** (migration 20 / queue 34 / agentops 42 / settings 71 / paths 29 / s4 12 / modes 53) + `py_compile` 14/14 файлов + smoke-подпись `AgentLoop.__init__(..., task_id, budget)`.

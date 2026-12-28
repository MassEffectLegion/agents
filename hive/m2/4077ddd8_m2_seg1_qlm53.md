# 4077ddd8-M2 — СЕГМЕНТНЫЙ ОТЧЁТ SUBTASK 1 (key_qlm53)

- **HTQ:** `a7f9b5fc-9eb2-4ea0-aea1-2103c646c5fb` (task8 = `4077ddd8`), **senior = bravo**
- **Стадия:** **M2** движка hive 0.6.0 — «Диспетчер + пул потоков (`max_parallel` из S7)»
- **Роль:** ИСПОЛНИТЕЛЬ SUBTASK 1 (ядро движка), координатор `key_qwen27b`
- **Контракт:** `E:\df_agents\shared\artifacts\4077ddd8_m2_coord.md` (§А, §Б.1, §Г)
- **Каталог результата:** `E:\df_agents\shared\artifacts\4077ddd8_m2\`
- **STAGING (только чтение):** `E:\df_agents\shared\artifacts\4077ddd8_in_m2\`
- **Режим:** READ-ONLY по окружению — SSH не вызывался, write на 1.88/aihive нет, git push нет, секреты не печатались
- **Дата:** 2026-12-23

## Файлы сегмента (все — только мои, чужих не трогал)

| Файл | Строк | Байт | Назначение |
|---|---|---|---|
| `kg_dispatcher.py` | 641 | 27 038 | диспетчер: тик, пул потоков, lease-renew, журнал событий, `snapshot/poll/submit/cancel` |
| `agent_loop_m2.patch` | 13 | 408 | 1 хунк: `task_id` в `_emit` (LF) |
| `kg_queue_m2.patch` | 13 | 946 | R2-FIX: `confirm_close(ok=True)` сбрасывает `lease_until/worker_id` (LF) |
| `test_dispatcher_m2.py` | 930 | 40 303 | приёмка (a)…(h) + R2-FIX (e) + сжатый M1-регресс (i), stdlib, tmp-БД |
| `4077ddd8_m2_seg1_qlm53.md` | — | — | этот отчёт |

---

## А. Что сделано (по пунктам контракта §Б.1)

### А.1 `kg_dispatcher.py` — публичный контракт §Б.1.1 (сигнатуры НЕ менял)

```python
Dispatcher(queue, store, api_factory, cfg=None, max_parallel=1, worker_id=None,
           lease_sec=300, tick_sec=1.0, level="basic", loop_factory=None,
           confirm_cb=None, materialize_worker_jobs=True, budget_factory=None)
```
Все 9 методов контракта на месте: `start()` (стр. 179), `stop(grace_sec=5.0)` (192),
`submit(...)` (213), `cancel(task_id, reason="")` (225), `running_count()` (248),
`snapshot()` (253), `poll(task_id=None, since_id=0, limit=500)` (258),
`wait_idle(timeout=10.0)` (279). Плюс модульные хелперы `max_parallel_for(level)`,
`_norm_level(level)`, `MAX_EVENTS = 2000`, класс `TaskCtx`.

**1. Тик (1–2 с, `tick_sec`)** — `_tick_loop` (291) → `_tick_once` (300):
`_reap()` → `_renew_due()` → `_drain_all()` → `_claim_loop()` → `_ticks += 1`.
Исключение в тике НЕ роняет поток: `try/except` + `_note_error("tick", exc)`
(пишет `last_error` и событие `engine_error`). `_claim_loop` (308):
`while len(self._active) < self.max_parallel: row = queue.claim_next(self.worker_id, self.lease_sec)`
→ `None` → выход; иначе `_spawn(row)` (322) → `Thread(target=self._run_task, daemon=True)`.

**2. `max_parallel` из S7** — `max_parallel_for(level)` = `kg_settings.MODE_MAX[level][0]`
→ **1/2/3** (ПЕРВАЯ компонента; вторая 0/2/4 — потолок `worker_jobs` внутри задачи, НЕ
число параллельных задач — решение В.7). Импорт `kg_settings` толерантный
(`try/except Exception`), fallback-таблица `{basic:1, mid:2, high:3}` + алиас
`medium→mid` (`_norm_level`).

**3. `_run_task(row, run_id)`** (worker-поток, ~стр. 397): свой `events = queue.Queue()`,
свой `stop = threading.Event()`, `session_id = store.create_session(model, task=prompt, ...)`
→ **сразу** `store.execute("UPDATE task_queue SET session_id=? WHERE id=?", (sid, tid))`
(FK `task_queue.session_id → sessions(id)`, сеттера в `kg_queue` нет — В.4) →
`budget = budget_factory(store, str(task_id), session_id)` (по умолчанию ленивый
`make_from_store`, при ошибке `None`) → `api = api_factory(cfg)` → `loop = loop_factory(...)`
→ `loop.run(prompt, session_id)` → `queue.finish(task_id, "done"|"failed"|"canceled", ...)`.
Любое исключение → `finish(..., "failed")`; `StopRequested` (ловится **по имени класса**,
без импорта `agent_loop`) → `canceled`. Задача НИКОГДА не остаётся в `in_progress`.

**4. `loop_factory`** — инъекция для тестов, сигнатура ровно контрактная:
`loop_factory(cfg, api, store, events, stop, task_id, budget, session_id) -> loop`
с `run(prompt, session_id)`. По умолчанию (`None`) — реальный `AgentLoop`, импорт
**ленивый внутри `_make_loop`**; на уровне модуля `requests`/`tkinter`/`AgentLoop` НЕ
импортируются (только stdlib: `json`, `queue`, `threading`, `time`, `datetime`).

**5. heartbeat/renew — ИЗ ТАЙМЕРА ДИСПЕТЧЕРА** — `_renew_due()` (369): период
`max(1.0, lease_sec/3)`; для каждого активного run'а
`ok = queue.renew_lease(task_id, worker_id, lease_sec)`; `ok == False` → `ctx.lease_lost = True`
+ `ctx.stop.set()` + событие `lease_lost`; **`finish` НЕ пишется** (задачу уже забрал reaper).
В `_run_task`/цикле продлений НЕТ. `_reap()` (342) после `reap_expired()` помечает
активные run'ы снятых задач `lease_lost` (кроме отменяемых) и тоже поднимает `stop`.

**6. `worker_jobs` материализация** (`materialize_worker_jobs=True`) — `_wj_start`:
`INSERT INTO worker_jobs(task_id, role, slot, model, prompt, status, session_id, started_at)
VALUES(?, 'worker', 0, ?, ?, 'running', ?, ?)`; `_wj_finish`: `UPDATE ... status='done'|'failed'|'canceled',
result=?, error=?, finished_at=?`. Колонки `lease_until`/`attempt` у `worker_jobs` **не
используются** (их нет в v2/v3 — В.2).

**7. Правила M3 НЕ реализованы** — retry/backoff, «не брать задачу, если level требует
больше слотов», `depends_on` отсутствуют; места помечены комментариями `# M3:`.

**8. `max_parallel=1` = поведение M1** — последовательный захват через `claim_next`
(`v_next_runnable`: priority ASC, scheduled_at, id ASC).

**9. Потокобезопасность** — `self._lock = threading.RLock()` вокруг `_active`, журнала,
счётчиков. Ключ `_active` — **`run_id` (монотонный), а НЕ `task_id`**: после потери аренды
reaper возвращает задачу в `new`, тик может взять её снова, пока старый поток доживает —
два run'а с одним `task_id` не затирают друг друга.

### А.2 `snapshot()` — форма §Б.1.2 (точно)

`{"running", "max_parallel", "worker_id", "level", "n_active", "active":[{task_id, level,
session_id, worker_id, started_at, elapsed_sec, status:"running"}], "queued", "done",
"failed", "canceled", "reaped_total", "ticks", "last_error"}` — `_snapshot_locked()`.
`queued` = `COUNT(task_queue WHERE status IN ('wait','new'))`; `running` = тик жив.

### А.3 `poll()` — форма §Б.1.3 (точно)

`{"events":[{id, task_id, type, ts, ...}], "since_id", "next_since_id", "tasks", "running",
"max_parallel"}`. `id` — монотонный курсор диспетчера; кольцевой буфер с потолком
`max_events=2000`. Перед выборкой `_drain_all()` дренажит per-task `Queue` в общий журнал,
и **`task_id` в каждом событии берётся от владельца очереди** (`payload.pop("task_id")` +
подстановка `ctx.task_id`) — UI адресует события по задаче независимо от патча `agent_loop`.
Фильтр `task_id=` и `limit=` поддержаны.

### А.4 `agent_loop_m2.patch` — ровно 1 хунк (§Б.1.4)

Контекст дословно из staging `hive_agent\agent_loop.py` (616 стр.), `_emit` = стр. **117–118**:
```python
    def _emit(self, etype: str, **payload) -> None:
        if self.task_id is not None:
            payload.setdefault("task_id", self.task_id)
        self.events.put({"type": etype, **payload})
```
`setdefault` (не перезапись) → явный `task_id=` в payload не даёт `TypeError`; при
`task_id is None` (путь 0.5.x) словарь события **побайтово идентичен** прежнему.
Хунк `@@ -114,7 +114,9 @@` (контекст: `self._t_start`, пустая строка, `# ---------- события ----------`,
`def _emit`, `self.events.put`, пустая строка, `def _check_stop`). Больше в `agent_loop.py`
ничего не тронуто (stop перед tool-call, `stop_reason="canceled"`, `ctx["stop"]` — M3).

### А.5 `kg_queue_m2.patch` — R2-FIX (§Б.1.5)

Контекст дословно из staging `v05_dev\kg_queue.py` (431 стр.), `confirm_close` = стр. **305–316**,
UPDATE = стр. **312–313**. Хунк `@@ -309,8 +309,9 @@`:
```python
            con.execute("UPDATE task_queue SET status=?, close_confirmed=1, finished_at=?, updated_at=?, "
                        "lease_until=NULL, worker_id=NULL WHERE id=?",
                        (status, now() if ok else None, now(), task_id))
```
Только это; остальные методы `kg_queue.py` не тронуты (P2P-контракт M1 принят senior'ом).

### А.6 `test_dispatcher_m2.py` — сценарии §Б.1.6

stdlib-only (`sqlite3`, `threading`, `tempfile`, `importlib`), tmp-БД, БЕЗ сети/tkinter/LLM.
`kg_queue.py` подгружается из артефактов M1 (`../4077ddd8_m1/kg/kg_queue.py`) или staging
(`../4077ddd8_in_m2/v05_dev/kg_queue.py`) — 431 строка не дублируется. Схема теста —
минимальный достаточный v2 + аддитивные объекты v3, **обязательно с `v_next_runnable` и
`v_task_board`** (иначе `claim_next`/`n_workers` падают). `Store` заменён на `MiniStore`
(ОДНО соединение + RLock, `check_same_thread=False`, WAL, `busy_timeout=5000`) — тот же
serialize-on-lock, что в 0.5.3. `SpyQueue` считает `renew/claim/reap` и умеет выключать
renew. Фейк-цикл — `FakeLoop` через `loop_factory` (кладёт `step`/`usage`/`final`, спит,
уважает `stop`, умеет падать, `Peak`/`Gate`/`obs` для замеров).

| Сценарий | Что проверяет | Проверок |
|---|---|---|
| **(a)** `high` | 3 задачи → `max_parallel=3` → 3 активных ОДНОВРЕМЕННО (Gate), `n_active==3`, `peak==3`, `worker_jobs(running)==3`, `v_task_board.n_workers==1` на каждую из 3, свои `session_id`, все `done` | 10 |
| **(b)** `basic` | `max_parallel==1`, пик==1, 3 задачи последовательно `done`; `medium→2` | 5 |
| **(c)** инвариант | `mid` (2), 5 задач: замер `running_count()` **ИЗ worker-потока** (`probe`) ≤ 2, пик==2 | 5 |
| **(d)** lease | d1: `lease_sec=3`, фейк спит 3.5 с → `renew_lease` вызывался и вернул True, `reaped_total==0`, задача `done`; d2: renew выключен, `lease_sec=1` → `reap_expired` сработал, `task_runs(kind='error', lease_expired)`, задача НЕ терминальна | 8 |
| **(e)** R2-FIX | `kg_queue_m2.patch` применяется к копии `kg_queue.py` (в tmp), `claim_task` → аренда заполнена → `confirm_close(ok=True)` → `status='done'`, `close_confirmed=1`, **`lease_until IS NULL AND worker_id IS NULL`** | 7 |
| **(f)** падение | фейк бросает → `failed`, `error` содержит причину, `snapshot()['failed']==1`, слот свободен, диспетчер жив, `worker_jobs(failed)==1`, следующая задача `done` | 8 |
| **(g)** cancel | `cancel(task_id)` → `canceled` за **≤ 1 с** (замер `time.monotonic`), слот освобождён, `snapshot()['canceled']==1`, повторный cancel → `False` | 7 |
| **(h)** poll | курсорная выборка порциями по 3: id строго возрастают (без дублей), у КАЖДОГО события `task_id ∈ {t1,t2}`, `step/usage/final` не потеряны у обеих задач, повторный poll с курсора → пусто, фильтр `task_id=`, ключи `tasks/running/max_parallel` | 8 |
| **(i)** M1-регресс | `claim_next` (worker_id/lease_until/attempt=1), `renew_lease` владельцу True / чужому False, `reap_expired` → `new`, `finish` идемпотентен (True→False), `cancel`→`canceled`, legacy `lease_until IS NULL` reaper не трогает | 8 |

Итого ~66 проверок, финал `ИТОГО: N/N PASS, 0 FAIL`, exit 0 при успехе.

---

## Б. Вывод тестов

**ПРОГОН НЕ ВЫПОЛНЕН.** У агентов `key_*` нет shell/интерпретатора Python, SSH запрещён ТЗ
(повтор R1 из M1, В.5 контракта). **stdout не выдумывался** — ниже точные команды и
ожидаемый вывод; прогон верифицирует senior на машине с Python.

```bat
:: 1) синтаксис
cd E:\df_agents\shared\artifacts\4077ddd8_m2
python -m py_compile kg_dispatcher.py test_dispatcher_m2.py

:: 2) приёмка M2 (тест сам найдёт kg_queue.py в ..\4077ddd8_m1\kg или ..\4077ddd8_in_m2\v05_dev)
python test_dispatcher_m2.py
:: ожидается: строки "  PASS  a1 ..." ... "  PASS  i8 ..."
::             "ИТОГО: 66/66 PASS, 0 FAIL", exit 0
:: (число проверок может отличаться на 1-2, если сценарий добавит/убавит check)

:: 3) M1-регресс (файл из артефактов M1; тест импортирует kg_queue/migrate_v2_to_v3 из своего каталога)
cd E:\df_agents\shared\artifacts\4077ddd8_m1\kg
python test_lease_reaper.py
:: ожидается: "ИТОГО: N/N PASS, 0 FAIL", exit 0

:: 4) применение патчей на чистой копии 0.5.3 (LF!)
cd <копия 0.5.3>
git apply --check -p1 E:\df_agents\shared\artifacts\4077ddd8_m2\agent_loop_m2.patch
git apply --check -p1 E:\df_agents\shared\artifacts\4077ddd8_m2\kg_queue_m2.patch
```

Что проверено **глазами** (не прогоном): сигнатуры `Dispatcher` совпадают с §Б.1.1
посимвольно; формы `snapshot()`/`poll()` — с §Б.1.2/Б.1.3; контекст обоих патчей сверен
чтением staging (`agent_loop.py` 117–118, `kg_queue.py` 312–313) и номера хунков посчитаны
по фактическим строкам; `kg_queue.py` API (`claim_next/claim_task/renew_lease/reap_expired/
finish/cancel`) сверен с исходником staging; `worker_jobs` DDL — из `schema_v2.sql`
(колонок `lease_until`/`attempt` действительно нет); `v_next_runnable`/`v_task_board` —
из `schema_v2.sql`, `engine_events`/`v_task_board_v3` — из `schema_v3.sql`.

---

## В. Открытые вопросы / риски / отклонения

1. **`kg_dispatcher.py` — 641 стр. вместо 250–350 по контракту.** Отклонение осознанное:
   объём дали docstring'и, комментарии «почему» и защитные ветки (`try/except` на каждом
   внешнем вызове, `TaskCtx` с `__slots__`, отдельные `_wj_start/_wj_finish/_journal/
   _engine_event/_drain_ctx`). Функционально контракт §Б.1.1–Б.1.3 выдержан, публичные
   сигнатуры не менялись. Если координатор требует уложиться в 350 — режем комментарии
   (код не меняется), скажите.
2. **`serialize-on-lock` (В.3 контракта) — подтверждаю честно:** `Store` в 0.5.3 = ОДНО
   соединение + RLock; в M2 диспетчер получает **один общий `Store`** (свой на задачу НЕ
   создаётся), записи из N потоков сериализуются на `Store._lock` + WAL. Это НЕ
   параллельная запись: пропускная способность записей = 1 поток. Per-thread соединения —
   M4. В тесте то же самое воспроизведено `MiniStore`.
3. **`lease_sec` и период renew.** Период = `max(1.0, lease_sec/3)` (как в контракте).
   При `lease_sec=1` период тоже 1.0 с → продление идёт «в упор» к истечению (reap в тике
   вызывается РАНЬШЕ renew). В тесте поэтому: (a)/(b)/(c)/(f)/(g)/(h) — `lease_sec=30`,
   (d1) — `lease_sec=3` (период 1 с, запас 2 с), (d2) — `lease_sec=1` (renew выключен).
   **Вопрос senior'у:** не стоит ли в проде держать `lease_sec >= 15` (или период
   `lease_sec/3` без минимума 1 с) — иначе на быстрых тиках возможен ложный reap.
4. **`reap_expired` + повторный захват.** После потери аренды задача возвращается в `new`,
   и тик **сразу берёт её снова** (attempt+1) — без ограничения попыток это может крутиться
   бесконечно. Ограничение `attempt < max_attempts` — **M3** (в M2 не реализовано осознанно,
   `# M3:` в коде). В тесте (d2) диспетчер останавливается сразу после фиксации reap.
5. **`worker_jobs.lease_until`/`attempt`** — в `schema_v3.sql` их нет (В.2); диспетчер
   опирается только на lease `task_queue`. Если senior хочет lease на детей — аддитивная
   `schema_v4`, вне объёма M2.
6. **`v_task_board.n_workers`** — в строке одной задачи максимум 1 (1 задача = 1 цикл в M2);
   критерий «3 задачи + high → n_workers=3» трактуется как «по 1 на каждую из 3» (В.1).
   Тест (a) проверяет именно это.
7. **`engine_events` пишется best-effort** (`try/except` внутри `_engine_event`) — движок
   работает и на схеме без `engine_events` (v2 до миграции).
8. **`api_factory`** — вызывается как `api_factory(cfg)`, если callable, иначе используется
   как объект. В тестах `None`. Стык с `agent_api_m2.py` (key_dsf4) — за координатором:
   если UI-мост передаёт фабрику с другой арностью, правится одна строка `_make_api`.
9. **`budget_factory`** — по умолчанию ленивый импорт `s4_budget.make_from_store(store,
   str(task_id), session_id)`; любая ошибка → `budget=None` (бюджет выключен, цикл не падает).
10. **Не сделано осознанно:** M3-правила (retry/backoff, слот-гейт по level, `depends_on`),
    M4 (per-thread `Store`), M5 (карточки UI), правки `agent_loop.py` кроме `_emit`.
11. **Прогон тестов** — единственный незакрытый пункт готовности (см. раздел Б). Команды
    зафиксированы; прогон на стороне senior/оператора (~30–40 с, сценарий (d1) спит 3.5 с).

---

## Г. Итог (5 строк)

1. **Ядро M2 сдано:** `kg_dispatcher.py` (641 стр.) — тик 1–2 с, пул потоков до
   `max_parallel` (1/2/3 из `MODE_MAX[level][0]`), `reap_expired` + renew аренд ИЗ ТАЙМЕРА
   ДИСПЕТЧЕРА, `worker_jobs` материализация, журнал событий с `task_id` у каждого,
   `snapshot()/poll()/submit()/cancel()/wait_idle()` по контракту §Б.1.1–Б.1.3.
2. **Патчи:** `agent_loop_m2.patch` (1 хунк, `_emit` + `setdefault("task_id")`, путь 0.5.x
   побайтово) и `kg_queue_m2.patch` (R2-FIX: `confirm_close(ok=True)` → `lease_until=NULL,
   worker_id=NULL`); оба LF, контекст дословно из staging, номера хунков посчитаны по файлу.
3. **Тест:** `test_dispatcher_m2.py` (930 стр., stdlib, tmp-БД, без сети/LLM) — сценарии
   (a)…(h) + R2-FIX + сжатый M1-регресс, ~66 проверок, exit 0 при успехе.
4. **Прогон НЕ выполнен** (нет shell, SSH запрещён ТЗ) — команды и ожидаемый вывод в
   разделе Б; stdout не выдумывался.
5. **Открыто senior'у:** объём файла (641 vs 250–350), `lease_sec` vs период renew,
   повторный захват после reap без лимита попыток (M3), трактовка `n_workers` (В.1).

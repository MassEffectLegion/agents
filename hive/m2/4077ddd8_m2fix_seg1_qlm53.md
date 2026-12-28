# 4077ddd8-M2-FIX — SUBTASK 1 (executor key_qlm53): FIX-1 + FIX-2 в `agent_api_m2.py`

Задача: HTQ 58fa9d64 (4077ddd8-M2-FIX), приёмка senior = NG по 3 пунктам.
Мой объём: FIX-1 (`tool_confirm` pop) + FIX-2 (диспетчер-синглтон) — ОДИН файл.
Спека: `4077ddd8_m2_fix_coord.md` §«SUBTASK 1». Эталон контракта (только чтение):
`test_ui_m2.py` секции (b) и (j).

## 0. Что сделано

| Пункт | Файл | Статус |
|---|---|---|
| FIX-1 (P1) `tool_confirm` не снимал запись pending | `4077ddd8_m2\agent_api_m2.py` | ВНЕСЕНО |
| FIX-2 (P1) диспетчер-синглтон не сохранялся в `self._agent_dispatcher` | `4077ddd8_m2\agent_api_m2.py` | ВНЕСЕНО |

Файл перезаписан ПОЛНОСТЬЮ (934 -> 938 строк, +4 = ровно 2 правки по 2 строки).
Правок ровно 2, обе аддитивные, в двух методах: `agent_start` (ветка 3) и
`tool_confirm`. Ничего не удалено, ни один существующий ключ ответа не изменён.

Не тронуто (как требует спека): `kg_dispatcher.py`, `test_dispatcher_m2.py`,
`test_ui_m2.py`, M1-артефакты, `agent_tab_m2.patch` (его ведёт key_dsf4).
Общих файлов/таблиц не трогал. SSH/git — не использовал.

## 1. DIFF-БЛОК 1 из 2 — FIX-1: `tool_confirm` снимает запись из `_agent_pending`

Файл `4077ddd8_m2\agent_api_m2.py`, метод `tool_confirm` (хвост метода).

### ДО (строки 869–874 исходного файла, 934 стр.)
```python
        rec["allow"] = bool(allow)
        rec["decision"] = decision
        rec["event"].set()
        tid = key[0] if isinstance(key, tuple) and len(key) == 2 else None
        return {"ok": True, "decision": decision, "tool_call_id": tool_call_id,
                "task_id": tid}
```

### ПОСЛЕ (строки 871–878 нового файла, 938 стр.)
```python
        rec["allow"] = bool(allow)
        rec["decision"] = decision
        with self._agent_pending_lock:
            self._agent_pending.pop(key, None)          # M2-FIX FIX-1: снять запись
        rec["event"].set()
        tid = key[0] if isinstance(key, tuple) and len(key) == 2 else None
        return {"ok": True, "decision": decision, "tool_call_id": tool_call_id,
                "task_id": tid}
```

Сдвиг +2 строки относительно оригинала — это вклад FIX-2 (он выше по файлу).
Отступы: 8 пробелов (`with`), 12 пробелов (`pop`) — внутри тела метода,
4-пробельная сетка соблюдена. `pop` — ПОД `_agent_pending_lock` (замок
`threading.Lock`, вложенного захвата нет: `rec` извлечён в предыдущем блоке,
замок уже отпущен). `rec["event"].set()` — ПОСЛЕ `pop`, чтобы ждущий поток не
увидел «запись есть, но уже снята». `pop(key, None)` — с default, поэтому
двойной pop в `_make_confirm_cb` (там свой `pop(key, None)` после выхода из
ожидания) безопасен и `KeyError` не даёт. В `_make_confirm_cb` pop НЕ
добавлялся (он там уже был).

## 2. DIFF-БЛОК 2 из 2 — FIX-2: диспетчер-синглтон сохраняется в `self._agent_dispatcher`

Файл `4077ddd8_m2\agent_api_m2.py`, метод `agent_start`, ветка 3 (M2-очередь).

### ДО (строки 503–506 исходного файла)
```python
        disp, dmsg = self._get_dispatcher(config, level)
        if disp is None:
            return {"ok": False, "message": dmsg or "движок 0.6.0 недоступен"}
        mp = self._sync_max_parallel(disp, level)
```

### ПОСЛЕ (строки 503–508 нового файла)
```python
        disp, dmsg = self._get_dispatcher(config, level)
        if disp is None:
            return {"ok": False, "message": dmsg or "движок 0.6.0 недоступен"}
        if self._agent_dispatcher is None:               # M2-FIX FIX-2: 1 объект на процесс
            self._agent_dispatcher = disp
        mp = self._sync_max_parallel(disp, level)
```

Отступы: 8 пробелов (`if`), 12 пробелов (присваивание). Присваивание стоит
ПОСЛЕ проверки `if disp is None: return ...` — поэтому при недоступном движке
(i3) `_agent_dispatcher` остаётся `None`. Условие `is None` обязательно:
на живом синглтоне (b8) повторный `agent_start` НЕ перезатирает объект, а
`_sync_max_parallel` (существующий, не тронут) обновляет `max_parallel`.

## 3. Построчный разбор (j) — гонка confirm, j1 → j9

Тест `test_ui_m2.py::test_confirm_race`. Подготовка теста: в `_agent_pending`
лежат ДВА pending с одинаковым `tool_call_id`: `("7","tc1")` и `("8","tc1")`
(ключи — кортежи строк, как их строит `_m2_pending_key`).

| Проверка | Что делает тест | Что делает код после FIX-1 | Итог |
|---|---|---|---|
| **j1** | `tool_confirm("tc1", True, "once", task_id="8")` → `ok is True` и `task_id == "8"` | `_m2_pick_pending_key(pending,"tc1","8")` → точное попадание `("8","tc1")`; `rec` найден, `decision is None` → ставим `allow/decision`, `pop(("8","tc1"))`, `event.set()`; `tid = key[0]` = `"8"` (строка, как в ключе) | PASS |
| **j2** | `("8","tc1")` больше НЕ в pending, а `("7","tc1")` — ещё в pending | `pop(key, None)` снял РОВНО `("8","tc1")`; вторая запись не тронута | PASS (до фикса: обе оставались → FAIL) |
| **j3** | `pending[("7","tc1")]["allow"] is False` | ключ `("7","tc1")` не выбирался и не менялся | PASS |
| **j4** | `tool_confirm("tc1", True, "always")` БЕЗ `task_id` → `ok is True` и `("7","tc1") not in pending` | `_m2_pick_pending_key(..., task_id=None)` → первый по порядку вставки кортеж с `k[1]=="tc1"` = `("7","tc1")` (FIFO); `rec` найден → `pop(("7","tc1"))` | PASS (до фикса: запись оставалась → FAIL) |
| **j5** | `tool_confirm("tc1", True)` на пустом pending → `ok is True, already is True` | `_m2_pick_pending_key` → `None` → `rec is None` → ранний `return {"ok": True, "already": True, "message": ...}` | PASS |
| **j6** | `tool_confirm("tcX", True, "bad-value")` → `ok is True` | `decision` невалиден → сводится к `"once"` (строка `decision = decision if decision in (...) else "once"` — не менялась); pending пуст → `already`-ветка, `ok=True`, без исключения | PASS |
| **j7** | поток-«воркер» вызывает `_make_confirm_cb("42")("tcZ","shell",{"cmd":"ls"})`; тест ждёт появления `("42","tcZ")` в pending | `_make_confirm_cb` кладёт запись под ключом `_m2_pending_key("42","tcZ")` = `("42","tcZ")` (код колбэка не менялся) | PASS |
| **j8** | `tool_confirm("tcZ", True, "session", task_id="42")`, затем `join` → поток завершился, `res is True` | `tool_confirm` находит `("42","tcZ")`, ставит `allow=True`, `pop` под замком, затем `event.set()`; ждущий поток выходит из `rec["event"].wait(0.25)` по `True`, делает свой `pop(key, None)` (no-op, default `None` — `KeyError` невозможен), возвращает `bool(rec["allow"])` = `True` | PASS |
| **j9** | ответ UI: `ok is True` и `decision == "session"` | `return {"ok": True, "decision": decision, ...}` — `decision` не подменяется | PASS |

Порядок «pop → event.set()» важен: если бы `event.set()` шёл первым, ждущий
поток мог бы успеть прочитать запись до снятия; сейчас к моменту пробуждения
записи в словаре уже нет, а локальная переменная `rec` у потока своя — гонки нет.

## 4. Построчный разбор (b) — параллельный гейт, b1 → b8

Тест `test_ui_m2.py::test_parallel_gate`. Ключевое: `make_api(..., dispatcher=disp)`
подменяет `_get_dispatcher` лямбдой `lambda config=None, level=None: (dispatcher, None)`,
которая НЕ присваивает `self._agent_dispatcher` — именно это ловил b5.

| Проверка | Что делает тест | Что делает код после FIX-2 | Итог |
|---|---|---|---|
| **b1** | 3 запуска `agent_start(..., {"level":"high"})` → все `ok is True` | ветка 3: `disp` не `None` → FIX-2 присваивает синглтон → `_sync_max_parallel` → `disp.submit(...)` → `{"ok": True, ...}`; guard «агент уже работает» в ветке 3 отсутствует (снят по M2) | PASS |
| **b2** | 3 разных `task_id` | `FakeDispatcher.submit` инкрементит `_next_id` (100→101,102,103); `tid` возвращается в ответе как есть | PASS |
| **b3** | `len(disp.submits) == 3` | каждый запуск доходит до `disp.submit(**kw)` (очередь — единственный вход) | PASS |
| **b4** | у всех ответов `max_parallel == 3` | `mp = _sync_max_parallel(disp, "high")` = `_m2_max_parallel("high")` = 3 (fallback-таблица / `kg_settings.MODE_MAX`), возвращается в ответе | PASS |
| **b5** | `api._agent_dispatcher is disp` | **FIX-2**: на первом запуске `self._agent_dispatcher is None` → присваиваем `disp`; на 2-м и 3-м — условие `is None` ложно, объект НЕ пересоздаётся | PASS (до фикса: `None` → FAIL) |
| **b6** | `level="basic"` → `max_parallel == 1` | `_m2_max_parallel("basic")` = 1 → `mp=1` в ответе | PASS |
| **b7** | `svc.cfg["engine"]["level"]="mid"`, `config={}` → `level=="mid"` и `max_parallel==2` | `_m2_level_of({}, cfg)` берёт `cfg["engine"]["level"]` → `"mid"`; `_m2_max_parallel("mid")` = 2 | PASS |
| **b8** | второй запуск на том же `api2` с `{"level":"high"}` → `max_parallel==3` и `int(d2.max_parallel)==3` | `_get_dispatcher` вернул тот же `d2`; FIX-2 не перезатирает (`is None` ложно); существующий `_sync_max_parallel` видит `cur=2 != 3` → `setattr(d2,"max_parallel",3)` → возвращает 3 | PASS |

## 5. Соседние проверки — почему не сломались

| Проверка | Почему зелёная |
|---|---|
| **c2** (ветка «без очереди») | `_m2_queue_enabled` → False → ветка 1 → `_agent_start_legacy(guard=True)`; до ветки 3 (где FIX-2) управление не доходит, `_get_dispatcher` не вызывается → `_agent_dispatcher is None` |
| **d6** (путь M1) | `_has_task_id` → True → ветка 2 → `_agent_start_legacy(guard=False)`; FIX-2 не исполняется → диспетчер не поднят |
| **i1/i2/i3** (движок недоступен) | настоящий `_get_dispatcher` вернул `(None, msg)` → `if disp is None: return ...` СТОИТ РАНЬШЕ FIX-2 → `_agent_dispatcher is None`, `_agent_worker is None` |
| **i4/i5** (submit бросает) | FIX-2 присвоил `_agent_dispatcher = disp` (это ожидаемо: диспетчер получен), `submit` бросил → `ok=False` с текстом ошибки; i5 проверяет только `_agent_running is False` — не затронуто |
| **a10/a11** | ветка 3 не создаёт поток и не выставляет `_agent_running` — не менялось |
| **j7–j9** | двойной `pop` безопасен (`pop(key, None)`), `already`-ветка (`rec.get("decision") is not None`) не затронута, т.к. pop происходит уже после установки `decision` и запись к тому моменту удалена |

## 6. Статическая верификация (python/shell у key-агентов нет, SSH запрещён ТЗ)

`py_compile` НЕ выполнялся — локального python/shell нет, SSH задачей запрещён.
Прогон `test_ui_m2.py` / `test_dispatcher_m2.py` делает senior на 1.33.
Вся нагрузка — на статическую корректность; что проверено перечитыванием:

1. **`total_lines` = 938** (было 934; +2 строки FIX-1, +2 строки FIX-2). Файл
   перечитан чанками до конца: `truncated=false` на строке 938, последняя строка —
   `            return {"ok": False, "message": str(e)}` (конец `rag_status`).
2. **Якоря до/после правок сверены по номерам строк** (новый файл):
   - 241 `if not isinstance(pending, dict):` (ориг. 241) — до FIX-2 сдвига нет;
   - 359 `queue_obj = self._make_queue(config)` (ориг. 359);
   - 420 `tid = str(task_id).strip()` (ориг. 420);
   - 503–508 — блок FIX-2 (ориг. 503–506 + 2 строки);
   - 545 `# --- M1: вход через очередь ...` (ориг. 541 + 4 = 545) — сходится;
   - 601 `api_client = self._make_agent_api_client(agent_cfg)` (ориг. 601);
   - 871–878 — блок FIX-1 (ориг. 869–874 + 2 строки от FIX-2); фактическим
     чтением подтверждено: 871 `rec["allow"]`, 872 `rec["decision"]`,
     873 `with self._agent_pending_lock:`, 874 `pop`, 875 `rec["event"].set()`,
     876 `tid = ...`, 877–878 `return`;
   - 938 — конец файла.
3. **Отступы**: 4-пробельная сетка; `with self._agent_pending_lock:` — 8 пробелов,
   `self._agent_pending.pop(key, None)` — 12; `if self._agent_dispatcher is None:` —
   8, `self._agent_dispatcher = disp` — 12. Табов нет.
4. **Синтаксис**: обе вставки — целые операторы внутри существующих блоков
   (`with`-блок и `if`-блок), скобки/двоеточия сбалансированы, продолжений строк
   не разорвано; комментарии `# M2-FIX FIX-1/FIX-2` — в конце строки, не ломают
   отступы.
5. **Побочный дефект при чанковой записи**: при первой сборке файла на стыке
   частей потерялась одна пустая строка (перед `# --- M1: вход через очередь`),
   из-за чего `total_lines` вышел 937 вместо 938. Обнаружено сверкой якорей,
   файл перезаписан заново целиком, пустая строка восстановлена, повторное
   чтение подтвердило 938 и корректный стык (строки 540–546).

## 7. Итог для приёмки

- FIX-1: `tool_confirm` снимает запись из `_agent_pending` под замком ДО
  `event.set()`; `task_id` в ответе — строкой из ключа. Ожидаемо зелёные: j1–j9.
- FIX-2: `agent_start` (ветка 3) сохраняет `disp` в `self._agent_dispatcher`
  при `is None`, ПОСЛЕ проверки `disp is None`. Ожидаемо зелёные: b1–b8.
- Соседние: c2, d6, i1–i5, a10/a11 — не затронуты (разбор в §5).
- Правок ровно 2 (diff-блоки §1 и §2), файл `4077ddd8_m2\agent_api_m2.py`
  перезаписан, 938 строк, UTF-8, LF.

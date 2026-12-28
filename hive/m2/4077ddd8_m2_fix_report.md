# 4077ddd8-M2-FIX — FINAL REPORT (HTQ 58fa9d64, task8=4077ddd8)

Координатор: key_qwen27b. Исполнители: key_qlm53 (FIX-1+FIX-2), key_dsf4 (FIX-3).
Senior / приёмка: bravo (c410 = NG по 3 пунктам, стенд 1.33).
Дата: 2026-12-23. Режим: READ-ONLY (ни SSH, ни write на 1.88/aihive, ни git push).

## ИТОГ

| Пункт NG | Файл | Статус |
|---|---|---|
| FIX-1 (P1) `tool_confirm` не снимал запись pending | `4077ddd8_m2\agent_api_m2.py` | ВНЕСЕНО (стр. 873–874) |
| FIX-2 (P1) диспетчер-синглтон не сохранялся | `4077ddd8_m2\agent_api_m2.py` | ВНЕСЕНО (стр. 506–507) |
| FIX-3 (P1) `agent_tab_m2.patch` — битые count/пустые контексты | `4077ddd8_m2\agent_tab_m2.patch` | ПЕРЕСОБРАН (8 хунков, Σdelta=296) |

Запреты соблюдены: `kg_dispatcher.py`, `test_dispatcher_m2.py`, `test_ui_m2.py`,
`agent_loop_m2.patch`, `kg_queue_m2.patch`, M1-артефакты — НЕ тронуты.
Правок в `agent_api_m2.py` ровно 2 (аддитивные, +4 строки: 934 → 938).

**ВАЖНО (честно):** `py_compile`, `pytest`, `git apply --check` ключами НЕ запускались —
у ключ-контура нет shell на 1.33, а SSH запрещён ТЗ (READ-ONLY). Вся верификация —
статическая (перечитывание файлов, сверка якорей по номерам строк, пересчёт count'ов
патча пофакту). Прогон 5 критериев приёмки — за senior на 1.33; готовые команды в §5.

---

## 1. FIX-1 — `tool_confirm` снимает запись из `_agent_pending`

Файл `E:\df_agents\shared\artifacts\4077ddd8_m2\agent_api_m2.py`, хвост `tool_confirm`.

ДО (ориг. 869–874):
```python
        rec["allow"] = bool(allow)
        rec["decision"] = decision
        rec["event"].set()
        tid = key[0] if isinstance(key, tuple) and len(key) == 2 else None
```

ПОСЛЕ (новые 871–876, подтверждено чтением файла):
```python
        rec["allow"] = bool(allow)
        rec["decision"] = decision
        with self._agent_pending_lock:
            self._agent_pending.pop(key, None)          # M2-FIX FIX-1: снять запись
        rec["event"].set()
        tid = key[0] if isinstance(key, tuple) and len(key) == 2 else None
```

Контракт закрыт: confirm с `task_id` снимает ровно `("8","tc1")` и возвращает `task_id="8"`
(j1/j2); confirm без `task_id` — первую по FIFO (j4); повторный confirm → `ok=True, already=True`
(j5, ветка не тронута). `pop` под `_agent_pending_lock`, вложенного захвата нет (`rec` извлечён
в предыдущем `with`). `pop` ДО `event.set()` — ждущий поток не видит «запись есть, но снята».
`pop(key, None)` с default → двойной pop в `_make_confirm_cb` (j8) безопасен, `KeyError` невозможен.
Ожидаемо зелёные: **j1–j9** (ранее FAIL: j2, j4).

## 2. FIX-2 — диспетчер-синглтон сохраняется в `self._agent_dispatcher`

Тот же файл, `agent_start`, ветка 3 (M2-очередь).

ДО (ориг. 503–506):
```python
        disp, dmsg = self._get_dispatcher(config, level)
        if disp is None:
            return {"ok": False, "message": dmsg or "движок 0.6.0 недоступен"}
        mp = self._sync_max_parallel(disp, level)
```

ПОСЛЕ (новые 503–508, подтверждено чтением):
```python
        disp, dmsg = self._get_dispatcher(config, level)
        if disp is None:
            return {"ok": False, "message": dmsg or "движок 0.6.0 недоступен"}
        if self._agent_dispatcher is None:               # M2-FIX FIX-2: 1 объект на процесс
            self._agent_dispatcher = disp
        mp = self._sync_max_parallel(disp, level)
```

Присваивание ПОСЛЕ `if disp is None: return` → при недоступном движке (i1–i3)
`_agent_dispatcher` остаётся `None`. Условие `is None` → живой синглтон не перезатирается (b8),
`max_parallel` обновляет существующий `_sync_max_parallel` (не тронут). Тест подменяет
`_get_dispatcher` лямбдой, которая не присваивает атрибут — именно это ловил b5.
Ожидаемо зелёные: **b1–b8** (ранее FAIL: b5). Соседние c2/d6/i1–i5/a10–a11 не затронуты
(ветки 1/2 не доходят до ветки 3) — разбор в `4077ddd8_m2fix_seg1_qlm53.md` §5.

## 3. FIX-3 — `agent_tab_m2.patch` пересобран

Корень NG: пустые контекстные строки были записаны как пустые (0 символов) вместо `" "`
во всех 8 хунках + сбитые `@@`-count'ы; `patch_count_check.py --fix` не чинил (тело битое).
Тела правок НЕ менялись — только заголовки `@@` и формат строк.

Входы: база (staging 0.5.3) `4077ddd8_in_m2\agent_tab.py` = 1922 стр.;
эталон senior `4077ddd8_m2fix\agent_tab.py` = 2218 стр. (py_compile rc=0).

| # | old_start,old_count → new_start,new_count | delta |
|---|---|---|
| 1 | 214,6 → 214,8 | +2 |
| 2 | 439,13 → 441,58 | +45 |
| 3 | 474,8 → 521,**18** (было 17) | +10 |
| 4 | 490,4 → **547**,44 (было 546) | +40 |
| 5 | 668,15 → **765**,47 (было 764) | +32 |
| 6 | 684,17 → **813**,48 (было 812) | +31 |
| 7 | **717,15** (было 718,14) → 877,**150** (было 147) | +135 |
| 8 | 1574,7 → **1869**,**8** (было 1866,7) | +1 |

Σdelta = 296 = 2218 − 1922 ✔; инвариант `new_start[k] = old_start[k] + Σ_{j<k} delta_j`
сходится во всех 8 ✔. old-сторона каждого хунка == база посимвольно, new-сторона == эталон
посимвольно (0 расхождений). Все пустые контексты = ровно `" "` (проверено чтением: строки
9, 96, 247, 399 файла). Файл: 408 строк, LF, UTF-8, `--- a/agent_tab.py` / `+++ b/agent_tab.py`.

Плюс чекер для senior: `4077ddd8_m2\patch_selfcheck.py` (220 стр., stdlib-only) — печатает
таблицу хунков и `OK`/`MISMATCH` (rc 0/1), проверяет инварианты 1–9, пути по умолчанию
указывают на базу/эталон выше.

---

## 4. Решения координатора по двум вопросам key_dsf4

1. **Границы контекста (не строго 3/3).** ПРИНЯТО как есть. Сохранены границы старого
   патча (х7: 4 сверху/1 снизу; х4: 2/2), которые верифицировались поштучно; delta и
   применимость от этого не меняются. Требование NG было «корректные `@@` + пустые
   контексты с пробелом», а не «канонический `git diff -U3`».
2. **Хунки 5 и 6 не слиты (git -U3 слил бы в один).** ПРИНЯТО как есть: 8 хунков,
   как в поручении. Слияние изменило бы только нумерацию заголовков, не тела.
   Если senior захочет канонический `git diff -U3` (7 хунков) — в
   `4077ddd8_m2fix_seg2_dsf4.md` есть готовая команда регенерации + diff-сверка тел.

Оба варианта проходят `git apply --check -p1` по построению (контекст взят из файлов,
count'ы пересчитаны по факту).

## 5. Критерии приёмки — что готово и что прогоняет senior

| # | Критерий | Состояние у ключей | Команда на 1.33 |
|---|---|---|---|
| 1 | py_compile 5/5 | НЕ запускался (нет python у ключей) | `python -m py_compile kg_dispatcher.py agent_api_m2.py test_dispatcher_m2.py test_ui_m2.py patch_count_check.py` |
| 2 | test_dispatcher_m2 69/69 | файл НЕ тронут (было 69/69) | `pytest test_dispatcher_m2.py -q` |
| 3 | test_ui_m2 106/106 (b5, j2, j4) | правки внесены, статически сведено к 106/106 | `pytest test_ui_m2.py -q` |
| 4 | git apply --check -p1, 3/3 | `agent_tab_m2.patch` пересобран; 2 других не тронуты | `git apply --check -p1 agent_tab_m2.patch` (на свежей staging) |
| 5 | M1-регресс 54/54 + 42/42 | M1-артефакты НЕ тронуты | `pytest test_lease_reaper.py test_backcompat_053.py -q` (PYTHONPATH=staging:staging/v05_dev) |

Доп. самопроверка патча без git: `python3 4077ddd8_m2/patch_selfcheck.py` → таблица 8
хунков + `хунков: 8  Σdelta=296  len(etalon)-len(base)=296` + `OK` (rc 0).

## 6. Артефакты (все перечитаны после записи, координатором)

| Файл (`E:\df_agents\shared\artifacts\4077ddd8_m2\`) | строк | note |
|---|---|---|
| `agent_api_m2.py` | 938 | FIX-1 (873–874) + FIX-2 (506–507), перечитан, якоря сходятся |
| `agent_tab_m2.patch` | 408 | 8 хунков, Σdelta=296, пустые контексты = `" "` |
| `patch_selfcheck.py` | 220 | stdlib-чекер инвариантов 1–9 для senior |
| `4077ddd8_m2fix_seg1_qlm53.md` | 179 | отчёт исполнителя FIX-1/FIX-2 (diff до/после, j1–j9, b1–b8) |
| `4077ddd8_m2fix_seg2_dsf4.md` | 136 | отчёт исполнителя FIX-3 (таблица хунков, дефекты) |
| `4077ddd8_m2_fix_report.md` | этот файл | финальный отчёт координатора |
| `..\4077ddd8_m2_fix_coord.md` | 169 | спека/разделение (стадия координатора) |

Не тронуто: `kg_dispatcher.py`, `test_dispatcher_m2.py`, `test_ui_m2.py`,
`agent_loop_m2.patch`, `kg_queue_m2.patch`, M1-артефакты.

## 7. Риски / что может вернуть senior

- Единственный реальный риск — отсутствие прогона у ключей: если статическая сверка
  где-то разошлась с фактом, это вскроется только на 1.33. Якоря FIX-1/FIX-2 и все 8
  хунков перечитаны из файлов (не из памяти), но pytest/git-rc=0 гарантировать не могу.
- Исполнители независимо поймали один и тот же класс дефекта — молчаливую потерю
  строки при чанковой записи (`file_write`+`file_write_append`): qlm53 потерял пустую
  строку (937 вместо 938), dsf4 «сплющил» х7 (old_count 7 вместо 15). Оба пойманы
  сверкой total_lines/якорей и перезаписаны целиком. Отсюда правило: после записи
  файла — обязательное перечитывание и сверка счётчиков, а не «файл записан».

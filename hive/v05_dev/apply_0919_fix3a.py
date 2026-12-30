# -*- coding: utf-8 -*-
"""apply_0919_fix3a.py — HIVE 0.9.19 FIX-3(a) (P3): вопрос => задача ждёт человека.

SPEC_0919_alfa.md §3 (воспроизведено в hive.db человека: task 3 = done при
human_request #7 kind='question' status='wait'):
  `report_to_human` пишет строку в human_request, НО НЕ меняет status задачи.
  Агент сразу после вопроса вызывает finish_task -> задача закрывается, а
  человек свой вопрос даже не видел.

ЧТО ДЕЛАЕТ ЭТОТ СКРИПТ (hive_agent/tools/report_tools.py, 3 хунка):
  hunk#1 — новый хелпер `_set_waiting_human(ctx, task_id)` ПЕРЕД def
           report_to_human (паттерн kg_queue.ask_human: UPDATE task_queue SET
           status='waiting_human' WHERE id=? AND status NOT IN (терминальные,
           уже waiting_human, need_confirm_close)). Канал доступа — как в
           _insert/_read_answer: ctx["store"] (Store цикла), иначе sqlite3 по
           cfg.db_path.
  hunk#2 — в report_to_human СРАЗУ после успешного INSERT human_request, если
           kind_db == 'question', синхронно зовём _set_waiting_human().
           Диспетчер waiting_human не берёт (v_next_runnable), а finish_task
           откажет (apply_0919_fix3b.py).
  hunk#3 — в ветке «человек не ответил за N с» (timeout) отдаём модели
           waiting_set/waiting_err + подсказку, что задача НЕ закрывается.

ВАЖНО про пост-проверку/идемпотентность: каждый хунк МЕНЯЕТ хотя бы одну
строку, входящую в свой якорь (докстринг / комментарий-разделитель / порядок
полей), поэтому после replace якорь гарантированно исчезает — пост-проверка
«anchor count==0» честная, а повторный прогон даёт ALREADY OK по done-маркеру.

ЧЕСТНО ПРО 'permission': SPEC §3 упоминает kind='question'|'permission', но
публичный API этого инструмента принимает только report|question|info (KIND_MAP;
RISK-1: CHECK human_request.kind IN ('question','confirm_close','permission',
'info')). Ветку 'permission' в report_to_human НЕ добавляем — это контракт
confirm-инструментов, а не отчётов. Гейт поставлен на фактический 'question'.
Отмечено в FINAL.md как NOTE, не MISS.

Механика — _apply0919_lib.run_apply (fail-closed, идемпотентность, EOL-aware).
Запуск: python apply_0919_fix3a.py --dry-run
        python apply_0919_fix3a.py [путь_к_дереву]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

REL = os.path.join("hive_agent", "tools", "report_tools.py")

# ------------------------------- hunk #1 ---------------------------------- #
# Якорь: def + первая строка докстринга. В REPL докстринг ПЕРЕПИСАН -> якорь
# после replace исчезает (иначе пост-проверка была бы нечестной).
A1 = (
    "def report_to_human(ctx: dict, args: dict | None = None) -> str:\n"
    '    """Отчёт/вопрос человеку через human_request.\n'
)

R1 = (
    "_WAIT_WHERE = (\"status NOT IN ('done','failed','canceled','waiting_human',\"\n"
    "               \"'need_confirm_close')\")\n"
    "\n"
    "\n"
    "def _set_waiting_human(ctx, task_id):\n"
    '    """0.9.19 FIX-3(a): синхронно перевести задачу в waiting_human.\n'
    "\n"
    "    Паттерн kg_queue.ask_human (m2/kg_queue.py): UPDATE task_queue SET\n"
    "    status='waiting_human' с WHERE-гейтом — терминальные (done/failed/\n"
    "    canceled), уже waiting_human и need_confirm_close НЕ трогаем, иначе\n"
    "    вопрос «оживлял» бы закрытую задачу.\n"
    "\n"
    "    Возвращает (True, '') если статус изменён, (False, причина) при ошибке\n"
    "    доступа к БД. Канал — как в _insert/_read_answer: ctx['store'] (Store\n"
    "    цикла), иначе sqlite3 по cfg.db_path.\n"
    '    """\n'
    "    if task_id is None:\n"
    '        return False, "task_id отсутствует — waiting_human не выставлен"\n'
    "    sql = (\"UPDATE task_queue SET status='waiting_human', updated_at=\"\n"
    "           \"strftime('%Y-%m-%dT%H:%M:%f+00:00','now') \"\n"
    '           "WHERE id=? AND " + _WAIT_WHERE)\n'
    "    st = _store_of(ctx)\n"
    "    if st is not None:\n"
    "        try:\n"
    "            cur = st.execute(sql, (int(task_id),))\n"
    "            changed = getattr(cur, \"rowcount\", 1)\n"
    "            _cm = getattr(st, \"commit\", None)\n"
    "            if callable(_cm):\n"
    "                try:\n"
    "                    _cm()\n"
    "                except Exception:  # noqa: BLE001\n"
    "                    pass\n"
    "        except Exception as e:  # noqa: BLE001\n"
    '            return False, "%s: %s" % (type(e).__name__, e)\n'
    "        return (changed != 0), \"\"\n"
    "    con = _fallback_con(ctx)\n"
    "    if con is None:\n"
    '        return False, "нет доступа к БД (ctx[\'store\'] не передан и db_path не задан)"\n'
    "    try:\n"
    "        cur = con.execute(sql, (int(task_id),))\n"
    "        con.commit()\n"
    "        return (cur.rowcount != 0), \"\"\n"
    "    except sqlite3.Error as e:\n"
    '        return False, "%s: %s" % (type(e).__name__, e)\n'
    "    finally:\n"
    "        try:\n"
    "            con.close()\n"
    "        except sqlite3.Error:\n"
    "            pass\n"
    "\n"
    "\n"
    "def report_to_human(ctx: dict, args: dict | None = None) -> str:\n"
    '    """Отчёт/вопрос человеку через human_request (0.9.19 FIX-3(a): question =>\n'
)
D1 = "def _set_waiting_human(ctx, task_id):\n"

# ------------------------------- hunk #2 ---------------------------------- #
# Якорь: хвост проверки req_id + пустая строка + комментарий-разделитель.
# В REPL комментарий-разделитель ПЕРЕПИСАН -> якорь после replace исчезает.
A2 = (
    '    if req_id is None:\n'
    '        return err("human_request записан, но id не получен — проверь таблицу",\n'
    '                   kind=kind_in, kind_db=kind_db)\n'
    '\n'
    '    # --- отчёт: человек увидит итог в панели «Вопросы», ждать нечего ---\n'
)

R2 = (
    '    if req_id is None:\n'
    '        return err("human_request записан, но id не получен — проверь таблицу",\n'
    '                   kind=kind_in, kind_db=kind_db)\n'
    '\n'
    '    # 0.9.19 FIX-3(a) (SPEC §3, P3): вопрос => задача ОБЯЗАНА уйти в\n'
    "    # waiting_human, иначе агент тут же зовёт finish_task и задача\n"
    "    # закрывается, а человек вопроса не видел (hive.db человека: task 3=done\n"
    "    # при human_request #7 kind='question' status='wait'). Диспетчер\n"
    "    # waiting_human не берёт (v_next_runnable); finish_task откажет\n"
    "    # (apply_0919_fix3b.py). Ошибка перевода НЕ роняет инструмент: вопрос\n"
    "    # уже записан — причину отдаём полями waiting_set/waiting_err.\n"
    '    waiting_set, waiting_err = True, ""\n'
    '    if kind_db == "question":\n'
    "        waiting_set, waiting_err = _set_waiting_human(ctx, task_id)\n"
    '\n'
    '    # --- отчёт (report/info): человек увидит итог в панели «Вопросы», ждать нечего ---\n'
)
D2 = "    # 0.9.19 FIX-3(a) (SPEC §3, P3): вопрос => задача ОБЯЗАНА уйти в\n"

# ------------------------------- hunk #3 ---------------------------------- #
# Ветка timeout: модель должна ЗНАТЬ, что задача переведена в waiting_human и
# закрывать её нельзя. Якорь уникален (answered=False, reason="timeout").
A3 = (
    "    return ok(request_id=req_id, kind=kind_in, kind_db=kind_db,\n"
    '              answered=False, status="wait", reason="timeout",\n'
)

R3 = (
    "    return ok(request_id=req_id, kind=kind_in, kind_db=kind_db,\n"
    '              answered=False, status="wait", reason="timeout",\n'
    "              # 0.9.19 FIX-3(a): задача в waiting_human — finish_task откажет\n"
    "              # (apply_0919_fix3b.py), ждём ответ человека, НЕ закрываем.\n"
    "              waiting_human=True, waiting_set=waiting_set, waiting_err=waiting_err,\n"
)
D3 = "              waiting_human=True, waiting_set=waiting_set, waiting_err=waiting_err,\n"

HUNKS = [(REL, A1, R1, D1), (REL, A2, R2, D2), (REL, A3, R3, D3)]

if __name__ == "__main__":
    main_entry("FIX-3A", HUNKS)

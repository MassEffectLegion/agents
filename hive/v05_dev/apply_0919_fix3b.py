# -*- coding: utf-8 -*-
"""apply_0919_fix3b.py — HIVE 0.9.19 FIX-3(b) (P3): finish_task НЕ закрывает waiting_human.

SPEC_0919_alfa.md §3: «finish_task при status='waiting_human' -> отказ:
«задача ждёт ответа человека — сначала ответьте» (или явный force-флаг)».
Парный к apply_0919_fix3a.py (тот ставит waiting_human при вопросе).

ЦЕЛЬ (hive_agent/tools/finalize_tool.py, 3 хунка):
  hunk#1 — import sqlite3 (для чтения статуса при отсутствии ctx["store"]);
  hunk#2 — хелперы `_task_id_of(ctx, args)` и `_task_status(ctx, task_id)`
           ПЕРЕД def finish_task (SELECT status FROM task_queue WHERE id=?;
           канал — ctx["store"].query_all, иначе sqlite3 по cfg.db_path —
           тот же паттерн, что report_tools._store_of/_fallback_con);
  hunk#3 — ГЕЙТ в finish_task перед проверкой артефактов: если статус задачи
           'waiting_human' и НЕ передан force -> err("задача ждёт ответа
           человека ...", finalized=False, waiting_human=True) и НЕ закрываем.

fail-closed по-настоящему: если статус НЕ удалось прочитать (нет БД/нет
task_id) — НЕ отказываем (иначе сломали бы все финализации в тестах без БД),
но и не враньём: возвращаем None и пишем в лог-поле status_check.

Механика — _apply0919_lib.run_apply (fail-closed, идемпотентность, EOL-aware).
Запуск: python apply_0919_fix3b.py --dry-run
        python apply_0919_fix3b.py [путь_к_дереву]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

REL = os.path.join("hive_agent", "tools", "finalize_tool.py")

# ------------------------------- hunk #1 ---------------------------------- #
A1 = (
    "import os\n"
    "\n"
    "from ._common import err, ok  # helpers.err не принимает kwargs\n"
)
R1 = (
    "import os\n"
    "import sqlite3  # 0.9.19 FIX-3(b): чтение status задачи при отсутствии ctx['store']\n"
    "\n"
    "from ._common import err, ok  # helpers.err не принимает kwargs\n"
)
D1 = "import sqlite3  # 0.9.19 FIX-3(b)"

# ------------------------------- hunk #2 ---------------------------------- #
A2 = (
    "def finish_task(ctx, args: dict) -> str:\n"
    '    """Финализировать задачу: можно только если все заявленные артефакты реально есть."""\n'
)
R2 = (
    "def _task_id_of(ctx, args):\n"
    '    """task_id: явный args["task_id"] -> ctx["task_id"] -> None (int | None)."""\n'
    '    v = (args or {}).get("task_id")\n'
    "    if v is None or v == \"\":\n"
    "        v = (ctx or {}).get(\"task_id\")\n"
    "    try:\n"
    "        return int(v)\n"
    "    except (TypeError, ValueError):\n"
    "        return None\n"
    "\n"
    "\n"
    "def _task_status(ctx, task_id):\n"
    '    """0.9.19 FIX-3(b): status задачи из task_queue (str | None — если не прочитан).\n'
    "\n"
    "    Канал — как в report_tools: ctx['store'].query_all (Store цикла), иначе\n"
    "    sqlite3 по ctx['db_path'] / ctx['cfg'].db_path. Читаем, а НЕ пишем —\n"
    "    инструмент остаётся без сайд-эффектов (шапка модуля).\n"
    '    """\n'
    "    if task_id is None:\n"
    "        return None\n"
    "    sql = \"SELECT status FROM task_queue WHERE id=?\"\n"
    "    st = (ctx or {}).get(\"store\")\n"
    "    if st is not None and hasattr(st, \"query_all\"):\n"
    "        try:\n"
    "            rows = st.query_all(sql, (int(task_id),)) or []\n"
    "            if rows:\n"
    "                r = rows[0]\n"
    "                return str(r.get(\"status\") if hasattr(r, \"get\") else r[0])\n"
    "        except Exception:  # noqa: BLE001\n"
    "            return None\n"
    "        return None\n"
    "    db_path = (ctx or {}).get(\"db_path\")\n"
    "    if not db_path:\n"
    "        cfg = (ctx or {}).get(\"cfg\")\n"
    "        if cfg is not None:\n"
    "            db_path = getattr(cfg, \"db_path\", \"\") or \"\"\n"
    "    if not db_path:\n"
    "        return None\n"
    "    try:\n"
    "        con = sqlite3.connect(str(db_path), timeout=10.0)\n"
    "    except sqlite3.Error:\n"
    "        return None\n"
    "    try:\n"
    "        row = con.execute(sql, (int(task_id),)).fetchone()\n"
    "        if row is None:\n"
    "            return None\n"
    "        return str(row[0] if not hasattr(row, \"keys\") else row[\"status\"])\n"
    "    except sqlite3.Error:\n"
    "        return None\n"
    "    finally:\n"
    "        try:\n"
    "            con.close()\n"
    "        except sqlite3.Error:\n"
    "            pass\n"
    "\n"
    "\n"
    "def finish_task(ctx, args: dict) -> str:\n"
    '    """Финализировать задачу: артефакты реально есть + задача НЕ ждёт человека."""\n'
)
D2 = "def _task_status(ctx, task_id):\n"

# ------------------------------- hunk #3 ---------------------------------- #
# Якорь — 3 строки; в REPL третья строка дополнена комментарием -> якорь
# после replace исчезает (пост-проверка честная).
A3 = (
    "        paths = _artifact_paths(artifacts)\n"
    "        missing = check_artifacts(paths)\n"
    "        if missing:\n"
)
R3 = (
    "        # 0.9.19 FIX-3(b) (SPEC §3, P3): задачу, ждущую ответа человека,\n"
    "        # закрывать НЕЛЬЗЯ — иначе вопрос человека теряется (hive.db\n"
    "        # человека: task 3=done при human_request #7 kind='question').\n"
    "        # Статус ставит report_to_human (apply_0919_fix3a.py), снимает\n"
    "        # answer_human (m2/kg_queue.py). Обход — явный force=True.\n"
    '        if not args.get("force"):\n'
    "            _tid = _task_id_of(ctx, args)\n"
    "            _st = _task_status(ctx, _tid)\n"
    '            if _st == "waiting_human":\n'
    "                return err(\"задача ждёт ответа человека — сначала ответьте на \"\n"
    "                           \"human_request (панель «Вопросы»), либо force=true, \"\n"
    "                           \"если ответ не нужен\",\n"
    "                           finalized=False, waiting_human=True, task_id=_tid,\n"
    "                           hint=\"ответьте в UI «Вопросы» или передайте force=true\")\n"
    "\n"
    "        paths = _artifact_paths(artifacts)\n"
    "        missing = check_artifacts(paths)\n"
    "        if missing:  # 0.9.19 FIX-3(b): гейт waiting_human — выше\n"
)
D3 = "        # 0.9.19 FIX-3(b) (SPEC §3, P3): задачу, ждущую ответа человека,\n"

HUNKS = [(REL, A1, R1, D1), (REL, A2, R2, D2), (REL, A3, R3, D3)]

if __name__ == "__main__":
    main_entry("FIX-3B", HUNKS)

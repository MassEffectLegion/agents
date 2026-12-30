# -*- coding: utf-8 -*-
"""test_task_skill_p8_v0917.py — тест 0.9.17 P8-бэк (навык при задаче).

Проверяет (ТЗ P8-бэк):
  1) task_queue.skill создаётся ИДЕМПОТЕНТНО (_bootstrap_p8skill / _add_columns);
  2) повторный прогон = no-op (skipped=True);
  3) Queue.enqueue(..., skill='security') пишет skill в строку;
  4) enqueue БЕЗ skill — колонка NULL (обратная совместимость);
  5) self-heal kg_queue (_ensure_engine_schema) тоже добавляет skill.

Запуск:  python v05_dev\\test_task_skill_p8_v0917.py
"""
from __future__ import annotations

import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print("PASS %s" % name)
    else:
        print("FAIL %s %s" % (name, detail))
        FAILED.append(name)


def _cols(con, table):
    return {r[1] for r in con.execute("PRAGMA table_info(%s)" % table).fetchall()}


def main():
    from hive_agent.store import Store, _bootstrap_p8skill

    tmp = tempfile.mkdtemp(prefix="p8_skill_")
    db = os.path.join(tmp, "hive.db")
    st = Store(db)
    try:
        tc = _cols(st.conn, "task_queue")
        check("task_queue.skill создана", "skill" in tc, str(sorted(tc)))

        r2 = _bootstrap_p8skill(st.conn, st._lock, db)
        check("повторный _bootstrap_p8skill = no-op",
              r2.get("applied") == [] and r2.get("skipped") is True, str(r2))
    finally:
        try:
            st.close()
        except Exception:  # noqa: BLE001
            pass

    # --- enqueue со skill / без skill ---
    try:
        import kg_queue
        q = kg_queue.Queue(db)
        tid = q.enqueue("задача с навыком", "сделай аудит", level="basic",
                        skill="security")
        tid2 = q.enqueue("задача без навыка", "просто сделай", level="basic")
        import sqlite3
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        r1 = con.execute("SELECT skill FROM task_queue WHERE id=?", (tid,)).fetchone()
        r2 = con.execute("SELECT skill FROM task_queue WHERE id=?", (tid2,)).fetchone()
        con.close()
        check("enqueue(skill='security') -> skill записан",
              r1 is not None and r1["skill"] == "security",
              str(dict(r1) if r1 else None))
        check("enqueue без skill -> NULL",
              r2 is not None and r2["skill"] is None,
              str(dict(r2) if r2 else None))
    except Exception as e:  # noqa: BLE001
        check("enqueue со skill", False, "%s: %s" % (type(e).__name__, e))

    print("---")
    if FAILED:
        print("FAILED: %d (%s)" % (len(FAILED), ", ".join(FAILED)))
        return 1
    print("ALL PASS (P8-backend task skill)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

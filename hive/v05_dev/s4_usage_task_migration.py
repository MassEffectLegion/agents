# -*- coding: utf-8 -*-
"""s4_usage_task_migration.py — hive v0.5.0 (199251a8 S4, bravo c280).

П.2 GAP-карты: Мост usage -> task_id.
  - ФАКТ (по стейджу 84efa2e): DDL usage живёт в v1 (hive_agent/schema.sql),
    v05_dev/schema_v2.sql таблицу usage НЕ трогает; колонки task_id в usage НЕТ.
    => «токены на задачу» собрать невозможно без моста.
  - Решение (аддитивное, по правилам v2):
      ALTER TABLE usage ADD COLUMN task_id TEXT;  (nullable; session_id TEXT PK)
      CREATE INDEX IF NOT EXISTS idx_usage_task ON usage(task_id);
      CREATE TABLE IF NOT EXISTS session_task(session_id TEXT PRIMARY KEY,
                                              task_id INTEGER REFERENCES task_queue(id));
      + колонки cost_rub / cached_rub уже в apply_s4 (usage.cost_rub — цена шага,
        пишет s4_pricing.record_step_cost).
  - apply_s4(con) идемпотентен (пререквизит apply_s4_idempotent в тесте):
    может вызываться на каждом старте Store.
  - backfill_usage_task_ids: старый usage -> task_id через
    sessions.task_id (v2) ИЛИ session_task (вручную/из worker_jobs).

SQLite-особенность: ALTER TABLE ADD COLUMN с NOT NULL+DEFAULT — только 3.3.7+,
поэтому колонки nullable. Формально DDL продублирован в s4_schema.sql (документ
свежей схемы v2.5); исполняется этот модуль (migrate_v1_to_v2.py ключом не тянется).
"""
from __future__ import annotations

import os
import sqlite3

S4_DDL = """
-- S4 (199251a8): мост usage<->task и цены шага (аддитивно, idempotent)
ALTER TABLE usage ADD COLUMN task_id TEXT;
CREATE INDEX IF NOT EXISTS idx_usage_task ON usage(task_id);
ALTER TABLE usage ADD COLUMN cost_rub REAL;
CREATE TABLE IF NOT EXISTS session_task (
    session_id TEXT PRIMARY KEY,
    task_id    INTEGER REFERENCES task_queue(id) ON DELETE SET NULL
);
"""


def _has_column(con: sqlite3.Connection, table: str, col: str) -> bool:
    try:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return False
    return any(r[1] == col for r in rows)


def apply_s4(con: sqlite3.Connection) -> dict:
    """Идемпотентное применение DDL S4. Возвращает {ok, added:[...]}.

    NOTE: не выполняет commit сам, если внешняя транзакция активна? — sqlite3
    модуль: DDL внутри транзакции допустим; commit вызываем явно (как в
    migrate_v1_to_v2.py — там тоже executescript + commit).
    """
    added = []
    if _has_column(con, "usage", "task_id"):
        con.execute("CREATE INDEX IF NOT EXISTS idx_usage_task ON usage(task_id)")
    else:
        con.execute("ALTER TABLE usage ADD COLUMN task_id TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS idx_usage_task ON usage(task_id)")
        added.append("usage.task_id")
    if _has_column(con, "usage", "cost_rub"):
        pass
    else:
        con.execute("ALTER TABLE usage ADD COLUMN cost_rub REAL")
        added.append("usage.cost_rub")
    con.execute(
        "CREATE TABLE IF NOT EXISTS session_task ("
        "session_id TEXT PRIMARY KEY,"
        "task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL)")
    con.commit()
    return {"ok": True, "added": added}


def backfill_usage_task_ids(con: sqlite3.Connection) -> int:
    """Заполнить usage.task_id для старых записей. Возвращает число обновлённых.

    Источники (в порядке приоритета):
      1) sessions.task_id (v2-колонка, если есть);
      2) session_task (вручную/из worker_jobs).
    """
    upd = 0
    if _has_column(con, "sessions", "task_id"):
        r = con.execute(
            "UPDATE usage SET task_id = (SELECT task_id FROM sessions"
            " WHERE sessions.id = usage.session_id)"
            " WHERE task_id IS NULL"
            " AND EXISTS (SELECT 1 FROM sessions WHERE sessions.id = usage.session_id"
            "             AND sessions.task_id IS NOT NULL)")
        upd += int(r.rowcount or 0)
    r = con.execute(
        "UPDATE usage SET task_id = CAST((SELECT task_id FROM session_task"
        " WHERE session_task.session_id = usage.session_id) AS TEXT)"
        " WHERE task_id IS NULL"
        " AND EXISTS (SELECT 1 FROM session_task"
        "             WHERE session_task.session_id = usage.session_id"
        "             AND session_task.task_id IS NOT NULL)")
    upd += int(r.rowcount or 0)
    con.commit()
    return upd


def link_session_to_task(con: sqlite3.Connection, session_id: str,
                         task_id: int) -> bool:
    """Явная связь сессии с задачей (для worker_jobs/перезапусков, где у
    sessions.task_id нет значения). Идемпотентно (ON CONFLICT DO UPDATE)."""
    con.execute(
        "INSERT INTO session_task(session_id, task_id) VALUES(?, ?)"
        " ON CONFLICT(session_id) DO UPDATE SET task_id=excluded.task_id",
        (session_id, task_id))
    con.commit()
    return True


def migrate_db_file(db_path: str, make_backup: bool = True) -> dict:
    """Файловый обёрнутый вызов (аналог migrate_v1_to_v2.migrate)."""
    import shutil, time
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)
    backup = None
    if make_backup:
        ts = time.strftime("%Y%m%d_%H%M%S")
        backup = f"{db_path}.bak_s4_{ts}"
        shutil.copy2(db_path, backup)
    con = sqlite3.connect(db_path)
    try:
        res = apply_s4(con)
        res["backfilled"] = backfill_usage_task_ids(con)
        res["backup"] = backup
        return res
    finally:
        con.close()


if __name__ == "__main__":
    import sys, tempfile
    db = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        tempfile.mkdtemp(), "s4mig.db")
    print(migrate_db_file(db))

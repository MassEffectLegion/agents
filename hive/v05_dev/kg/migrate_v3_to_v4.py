# -*- coding: utf-8 -*-
"""migrate_v3_to_v4.py — идемпотентная миграция v3 -> v4 (079a96cf, Hive 0.6.1).

По образцу migrate_v2_to_v3.py: бэкап -> каждый ALTER в try/except OperationalError
("duplicate column" -> skipped) -> executescript(task_usage + вьюха) ->
schema_version='4'. НИКАКИХ DROP существующих объектов (вьюху v_task_usage_board
можно пересоздавать: DROP VIEW относится ТОЛЬКО к нашей новой вьюхе).
Повторный прогон -> skipped непуст, ok=True.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_V4 = os.path.join(HERE, "schema_v4.sql")

NEW_COLUMNS = [
    ("task_queue", "role"),
    ("task_queue", "logic"),
]


def _connect(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    return con


def migrate(db_path: str) -> dict:
    """-> {ok, added[], skipped[], version_after}. Никогда не бросает на идемпотентном прогоне."""
    res = {"ok": False, "added": [], "skipped": [], "version_after": None, "error": None}
    if not db_path or not os.path.isfile(db_path):
        res["error"] = "db not found: %r" % (db_path,)
        return res
    bak = "%s.bak_v3_%s" % (db_path, os.path.getsize(db_path))
    try:
        if not os.path.isfile(bak):
            shutil.copy2(db_path, bak)
        con = _connect(db_path)
        try:
            for table, col in NEW_COLUMNS:
                try:
                    con.execute("ALTER TABLE %s ADD COLUMN %s TEXT" % (table, col))
                    res["added"].append("%s.%s" % (table, col))
                except sqlite3.OperationalError as e:
                    if "duplicate column" in str(e).lower():
                        res["skipped"].append("%s.%s" % (table, col))
                    else:
                        raise
            with open(SCHEMA_V4, "r", encoding="utf-8") as f:
                tail = f.read()
            # выполняем только часть файла ПОСЛЕ ALTER (они сделаны выше — идемпотентно)
            tail = "\n".join(l for l in tail.split("\n")
                             if not l.strip().startswith("ALTER TABLE "))
            con.executescript(tail)
            # schema_meta может отсутствовать (свежие тестовые БД) ИЛИ иметь
            # старую структуру (key,value) без колонки schema_version:
            con.execute("CREATE TABLE IF NOT EXISTS schema_meta ("
                        "schema_version TEXT, updated_at TEXT)")
            cols = [r[1] for r in con.execute("PRAGMA table_info(schema_meta)")]
            if "schema_version" not in cols:
                con.execute("ALTER TABLE schema_meta ADD COLUMN schema_version TEXT")
            if "updated_at" not in cols:
                con.execute("ALTER TABLE schema_meta ADD COLUMN updated_at TEXT")
            con.execute("INSERT OR IGNORE INTO schema_meta(schema_version, updated_at) "
                        "VALUES('0', strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))")
            con.execute("UPDATE schema_meta SET schema_version='4'")
            con.commit()
            row = con.execute("SELECT schema_version FROM schema_meta LIMIT 1").fetchone()
            res["version_after"] = str(row["schema_version"]) if row else "4"
            res["ok"] = True
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001
        res["error"] = "%s: %s" % (type(e).__name__, e)
    return res


def main(argv):
    if len(argv) < 2:
        print("usage: python migrate_v3_to_v4.py <db_path>")
        return 2
    r = migrate(argv[1])
    print(r)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

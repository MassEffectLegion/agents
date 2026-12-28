"""Миграция sqlite-базы hive_agent v1 -> v2 (задача 199251a8, п.1 ТЗ).

Принципы:
  * аддитивность: только CREATE ... IF NOT EXISTS / INSERT OR IGNORE, ничего не удаляем;
  * идемпотентность: повторный запуск безопасен (проверяется тестом);
  * перед любой миграцией — файл-бэкап *.bak_v1_<ts> (требование человека по окнам/апергрейдам);
  * версия хранится в schema_meta.schema_version; при version>=2 миграция пропускается;
  * secrets не трогаются.

Использование:
    python migrate_v1_to_v2.py <path/to/hive.db> [--dry-run] [--schema schema_v2.sql]
Код-интеграция: Store.__init__ -> migrate(self.path) (один вызов при старте).
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time

TARGET_VERSION = 2
_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SCHEMA = os.path.join(_HERE, "schema_v2.sql")

# Что обязано выжить после миграции (контрольный список для теста/приёмки).
MUST_KEEP_TABLES = [
    "schema_meta", "sessions", "messages", "tool_events", "usage",
    "rag_chunks", "rag_settings", "notes",
]
NEW_TABLES = [
    "task_queue", "task_runs", "checkpoints", "human_request", "coordination",
    "lives", "sleep_state", "tools_pending", "artifacts", "worker_jobs",
    "tool_profiles", "app_settings",
]


def _version(con: sqlite3.Connection) -> int:
    try:
        row = con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def _tables(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def backup_file(db_path: str) -> str:
    """Копия базы (+ WAL-соседей) перед изменением. Возвращает путь бэкапа."""
    ts = time.strftime("%Y%m%d_%H%M%S")
    dst = f"{db_path}.bak_v1_{ts}"
    shutil.copy2(db_path, dst)
    for suffix in ("-wal", "-shm"):
        side = db_path + suffix
        if os.path.isfile(side):
            shutil.copy2(side, dst + suffix)
    return dst


def migrate(db_path: str, schema_sql_path: str = DEFAULT_SCHEMA,
            dry_run: bool = False, make_backup: bool = True) -> dict:
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)

    before_sql = open(schema_sql_path, encoding="utf-8").read()
    con = sqlite3.connect(db_path)
    try:
        v_before = _version(con)
        t_before = _tables(con)
        missing_keep = [t for t in MUST_KEEP_TABLES if t not in t_before]
        if missing_keep:
            # База не похожа на v1 -> не лезем (иначе мигрируем чужой файл).
            raise RuntimeError("not_a_hive_db; missing=" + ",".join(missing_keep))

        if v_before >= TARGET_VERSION:
            return {"ok": True, "skipped": True, "version_before": v_before,
                    "version_after": v_before, "created": [], "backup": None}

        if dry_run:
            return {"ok": True, "skipped": False, "dry_run": True,
                    "version_before": v_before, "version_after": TARGET_VERSION,
                    "will_create": [t for t in NEW_TABLES if t not in t_before],
                    "backup_needed": make_backup}

        backup = backup_file(db_path) if make_backup else None
        con.executescript(before_sql)
        con.execute(
            "INSERT INTO schema_meta(key,value) VALUES('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(TARGET_VERSION),))
        con.execute(
            "INSERT INTO schema_meta(key,value) VALUES('migrated_at',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),))
        con.commit()

        t_after = _tables(con)
        lost = [t for t in MUST_KEEP_TABLES if t not in t_after]
        created = sorted(t for t in NEW_TABLES if t in t_after and t not in t_before)
        if lost:
            raise RuntimeError("migration_lost_tables=" + ",".join(lost))
        return {"ok": True, "skipped": False, "version_before": v_before,
                "version_after": _version(con), "created": created,
                "kept": [t for t in MUST_KEEP_TABLES if t in t_after],
                "backup": backup}
    finally:
        con.close()


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:]]
    dry = "--dry-run" in args
    args = [a for a in args if not a.startswith("--")]
    schema = DEFAULT_SCHEMA
    if "--schema" in argv:
        schema = argv[argv.index("--schema") + 1]
        args = [a for a in args if a != schema]
    if not args:
        print(__doc__)
        return 2
    try:
        res = migrate(args[0], schema, dry_run=dry)
    except Exception as exc:  # noqa: BLE001
        print("MIGRATE FAIL:", repr(exc)[:300])
        return 1
    for k, v in res.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

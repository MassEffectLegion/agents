"""Миграция sqlite-базы hive_agent v2 -> v3 (стадия M1 движка 0.6.0, задача 4077ddd8).

Принципы (те же, что у migrate_v1_to_v2.py):
  * аддитивность: только ADD COLUMN / CREATE ... IF NOT EXISTS, ничего не удаляем и не DROP;
  * идемпотентность: повторный запуск безопасен. sqlite НЕ умеет `ADD COLUMN IF NOT EXISTS`,
    поэтому каждый ALTER обёрнут в try/except sqlite3.OperationalError по имени колонки
    (duplicate column name -> считаем «уже есть»);
  * перед изменением — файл-бэкап *.bak_v2_<ts> (требование человека по апгрейдам);
  * версия хранится в schema_meta.schema_version; при version>=3 миграция пропускается;
  * секреты не трогаются.

Что добавляет v3 (см. schema_v3.sql):
  task_queue: worker_id TEXT, lease_until TEXT, attempt INTEGER NOT NULL DEFAULT 0,
              max_attempts INTEGER NOT NULL DEFAULT 3;
  индексы:    idx_tq_lease(status, lease_until), idx_tq_worker(worker_id, status);
  таблица:    engine_events(id, ts, task_id, worker_id, kind, payload) + индексы;
  вьюха:      v_task_board_v3 (аддитивно, v_task_board из v2 не трогаем).

Использование:
    python migrate_v2_to_v3.py <path/to/hive.db> [--dry-run]
Код-интеграция: Store.__init__ -> migrate_v2_to_v3.migrate(self.path) (после v1->v2).
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time

TARGET_VERSION = 3
_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SCHEMA = os.path.join(_HERE, "schema_v3.sql")

# Колонки, которые обязаны появиться в task_queue (порядок = порядок ALTER).
NEW_COLUMNS = [
    ("worker_id", "TEXT"),
    ("lease_until", "TEXT"),
    ("attempt", "INTEGER NOT NULL DEFAULT 0"),
    ("max_attempts", "INTEGER NOT NULL DEFAULT 3"),
]

# Что обязано выжить после миграции (контрольный список для приёмки).
MUST_KEEP_TABLES = [
    "schema_meta", "sessions", "messages", "tool_events", "usage",
    "rag_chunks", "rag_settings", "notes",
    "task_queue", "task_runs", "checkpoints", "human_request", "coordination",
    "lives", "sleep_state", "tools_pending", "artifacts", "worker_jobs",
    "tool_profiles", "app_settings",
]
NEW_TABLES = ["engine_events"]
NEW_VIEWS = ["v_task_board_v3"]

# Идемпотентные объекты (IF NOT EXISTS) — берутся из schema_v3.sql как есть.
_IDEMPOTENT_MARKERS = ("CREATE INDEX IF NOT EXISTS", "CREATE TABLE IF NOT EXISTS",
                       "CREATE VIEW IF NOT EXISTS", "INSERT OR IGNORE", "UPDATE ")


def _version(con: sqlite3.Connection) -> int:
    try:
        row = con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def _tables(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def backup_file(db_path: str) -> str:
    """Копия базы (+ WAL-соседей) перед изменением. Возвращает путь бэкапа."""
    ts = time.strftime("%Y%m%d_%H%M%S")
    dst = f"{db_path}.bak_v2_{ts}"
    shutil.copy2(db_path, dst)
    for suffix in ("-wal", "-shm"):
        side = db_path + suffix
        if os.path.isfile(side):
            shutil.copy2(side, dst + suffix)
    return dst


def _split_statements(sql_text: str) -> list[str]:
    """Разбить schema_v3.sql на операторы (по ';' в конце строки), убрав комментарии '--'."""
    stmts: list[str] = []
    buf: list[str] = []
    for raw in sql_text.splitlines():
        line = raw.split("--", 1)[0].rstrip()
        if not line.strip():
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmts.append("\n".join(buf).strip().rstrip(";").strip())
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        stmts.append(tail.rstrip(";").strip())
    return [s for s in stmts if s]


def _apply_columns(con: sqlite3.Connection, dry_run: bool) -> dict:
    """ALTER TABLE task_queue ADD COLUMN ... — по одной, с try/except OperationalError."""
    have = _columns(con, "task_queue")
    added, skipped = [], []
    for name, decl in NEW_COLUMNS:
        if name in have:
            skipped.append(name)
            continue
        if dry_run:
            added.append(name)
            continue
        try:
            con.execute(f"ALTER TABLE task_queue ADD COLUMN {name} {decl}")
            added.append(name)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "duplicate column" in msg or "already exists" in msg:
                skipped.append(name)          # гонка/повтор — колонка уже есть
            else:
                raise
    return {"added_columns": added, "skipped_columns": skipped}


def _apply_idempotent(con: sqlite3.Connection, schema_sql_path: str, dry_run: bool) -> list[str]:
    """Прогнать из schema_v3.sql всё, что само по себе идемпотентно (IF NOT EXISTS / INSERT OR IGNORE)."""
    text = open(schema_sql_path, encoding="utf-8").read()
    done: list[str] = []
    for stmt in _split_statements(text):
        up = stmt.upper().lstrip()
        if up.startswith("ALTER TABLE"):
            continue                          # колонки — отдельным путём (_apply_columns)
        if not any(up.startswith(m.upper()) for m in _IDEMPOTENT_MARKERS):
            continue
        if dry_run:
            done.append(stmt.splitlines()[0][:80])
            continue
        con.execute(stmt)
        done.append(stmt.splitlines()[0][:80])
    return done


def migrate(db_path: str, schema_sql_path: str = DEFAULT_SCHEMA,
            dry_run: bool = False, make_backup: bool = True) -> dict:
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)

    con = sqlite3.connect(db_path)
    try:
        v_before = _version(con)
        t_before = _tables(con)
        missing_keep = [t for t in MUST_KEEP_TABLES if t not in t_before]
        if missing_keep:
            # База не похожа на v2 -> не лезем (иначе мигрируем чужой файл).
            raise RuntimeError("not_a_hive_v2_db; missing=" + ",".join(missing_keep))

        cols_before = _columns(con, "task_queue")
        need_cols = [n for n, _ in NEW_COLUMNS if n not in cols_before]
        need_tables = [t for t in NEW_TABLES if t not in t_before]
        need_views = [v for v in NEW_VIEWS if v not in t_before]

        if v_before >= TARGET_VERSION and not need_cols and not need_tables and not need_views:
            return {"ok": True, "skipped": True, "version_before": v_before,
                    "version_after": v_before, "added_columns": [], "created": [],
                    "backup": None}

        if dry_run:
            return {"ok": True, "skipped": False, "dry_run": True,
                    "version_before": v_before, "version_after": TARGET_VERSION,
                    "will_add_columns": need_cols, "will_create_tables": need_tables,
                    "will_create_views": need_views, "backup_needed": make_backup}

        backup = backup_file(db_path) if make_backup else None

        col_res = _apply_columns(con, dry_run=False)
        idem = _apply_idempotent(con, schema_sql_path, dry_run=False)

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
        if lost:
            raise RuntimeError("migration_lost_tables=" + ",".join(lost))
        cols_after = _columns(con, "task_queue")
        still_missing = [n for n, _ in NEW_COLUMNS if n not in cols_after]
        if still_missing:
            raise RuntimeError("migration_missing_columns=" + ",".join(still_missing))

        created = sorted(t for t in NEW_TABLES + NEW_VIEWS if t in t_after and t not in t_before)
        return {"ok": True, "skipped": False, "version_before": v_before,
                "version_after": _version(con),
                "added_columns": col_res["added_columns"],
                "skipped_columns": col_res["skipped_columns"],
                "created": created, "idempotent_statements": len(idem),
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

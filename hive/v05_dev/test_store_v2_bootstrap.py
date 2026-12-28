# -*- coding: utf-8 -*-
"""test_store_v2_bootstrap.py (1f2e9eab, v0.5.2) — схемы v0.5.x обязаны появляться сами.

root cause (замерено rest#129): Store(db_path) — как его создают agent_api.py:115 и
agent_tab.py:453 — поднимал только 8 таблиц v1. Таблиц планировщика (task_queue/task_runs/
human_request/checkpoints/sleep_state/coordination/lives/tools_pending/artifacts) не было
вовсе: Queue.enqueue -> "no such table: task_queue". Миграция v05_dev/migrate_v1_to_v2.py
спроектирована под вызов из Store.__init__ (её docstring:12 и v05_dev/199251a8_
integration_guide_key_gemma.md:80), но вызова в store.py не было -> пункты 5 (планировщик)
и 6 (сон при пустой очереди) приёмки 199251a8 в СОБРАННОМ клиенте не работали; тесты
v05_dev применяли schema_v2.sql вручную и дефект не видели.

Запуск:  python test_store_v2_bootstrap.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0.
"""
import os
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(HERE)
for _p in (ROOT, os.path.join(ROOT, "v05_dev")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PASS, FAIL = 0, 0


def chk(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS %s" % label + (" " + str(extra)[:90] if extra else ""))
    else:
        FAIL += 1
        print("  FAIL %s" % label + (" " + str(extra)[:150] if extra else ""))


V1_TABLES = ["schema_meta", "sessions", "messages", "tool_events", "usage",
             "rag_chunks", "rag_settings", "notes"]
V2_TABLES = ["task_queue", "task_runs", "checkpoints", "human_request", "coordination",
             "lives", "sleep_state", "tools_pending", "artifacts", "worker_jobs",
             "tool_profiles", "app_settings"]


def tables(db):
    con = sqlite3.connect(db)
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    finally:
        con.close()


def seed_v1_db(path, with_row=True):
    """База ровно как v1 (schema.sql) — эмуляция базы клиента версии 0.4.x/0.5.1."""
    con = sqlite3.connect(path)
    con.executescript(open(os.path.join(ROOT, "hive_agent", "schema.sql"),
                           encoding="utf-8").read())
    if with_row:
        con.execute(
            "INSERT INTO sessions(id,created_at,updated_at,task,model,status) "
            "VALUES('s1','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',"
            "'задача','m1','active')")
    con.commit()
    con.close()


def main():
    print("== test_store_v2_bootstrap: repo=%s" % ROOT)
    if not os.path.isfile(os.path.join(ROOT, "hive_agent", "store.py")):
        print("  FAIL repo_root неверный: %s" % ROOT)
        return 1
    import hive_agent.store as bs
    Store = bs.Store
    tmp = tempfile.mkdtemp(prefix="kg_bs_")
    try:
        # 1) чистая база: один Store() обязан дать v1 + v2
        db = os.path.join(tmp, "fresh.db")
        st = Store(db)
        got = tables(db)
        chk("v1_tables_present", not [t for t in V1_TABLES if t not in got],
            [t for t in V1_TABLES if t not in got])
        chk("v2_tables_present", not [t for t in V2_TABLES if t not in got],
            [t for t in V2_TABLES if t not in got])
        info = getattr(st, "schema_bootstrap", None)
        chk("bootstrap_reported", isinstance(info, dict), info)
        chk("bootstrap_applied_v2", "schema_v2.sql" in (info or {}).get("applied", []))
        chk("bootstrap_no_error", not (info or {}).get("error"), (info or {}).get("error"))

        # 2) очередь реально работает на базе, созданной клиентом (было: no such table)
        from kg_queue import Queue
        q = Queue(db)
        try:
            tid = int(q.enqueue("t1", "p1", level="basic"))
            chk("queue_enqueue_ok", tid > 0, "id=%s" % tid)
            task = q.claim_next()
            chk("queue_claim_ok", bool(task) and task["id"] == tid)
            chk("queue_sleep_gate", q.should_sleep() is False)
            rid = q.propose_close(tid, "итог")
            chk("queue_propose_close", rid > 0 and
                q.board()[0]["status"] == "need_confirm_close", q.board()[0]["status"])
            chk("queue_confirm_close", q.confirm_close(tid, ok=True) is True and
                q.board()[0]["status"] == "done")
        except Exception as e:
            chk("queue_enqueue_ok", False, "%s: %s" % (type(e).__name__, e))

        # 3) идемпотентность: второй Store() не роняет, таблиц столько же, бэкапа нет
        n_before = len(tables(db))
        st2 = Store(db)
        info2 = getattr(st2, "schema_bootstrap", {}) or {}
        chk("second_store_idempotent", len(tables(db)) == n_before, info2.get("error"))
        chk("second_store_no_backup", not info2.get("backup"))

        # 4) база v1 с данными: перед первым расширением схемы — обязательный бэкап,
        #    данные обязаны выжить
        db2 = os.path.join(tmp, "withdata.db")
        seed_v1_db(db2)
        st3 = Store(db2)
        info3 = getattr(st3, "schema_bootstrap", {}) or {}
        chk("backup_before_expand",
            bool(info3.get("backup")) and os.path.isfile(info3["backup"]),
            info3.get("backup"))
        chk("data_survived", sqlite3.connect(db2).execute(
            "SELECT 1 FROM sessions WHERE id='s1'").fetchone() is not None)
        chk("version_bumped_to_2", sqlite3.connect(db2).execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == "2")

        # 5) нет v05_dev-DDL -> клиент обязан стартануть на v1, причина — в отчёте
        db3 = os.path.join(tmp, "nov2.db")
        orig = bs._v2_schema_files
        bs._v2_schema_files = lambda: []
        try:
            st4 = Store(db3)
            info4 = st4.schema_bootstrap
            chk("missing_ddl_no_crash", os.path.isfile(db3))
            chk("missing_ddl_reported", bool(info4.get("skipped")) and
                bool(info4.get("error")), info4)
            chk("fallback_v1_works", "sessions" in tables(db3))
        except Exception as e:
            chk("missing_ddl_no_crash", False, "%s: %s" % (type(e).__name__, e))
        finally:
            bs._v2_schema_files = orig

        # 6) frozen/пути: v05_dev ищется в dev, в _MEIPASS и рядом с exe
        dirs = bs._v2_schema_dirs()
        chk("schema_dirs_include_dev",
            any(d.endswith(os.path.join("v05_dev", "")) or d.endswith("v05_dev")
                for d in dirs), dirs[:2])
        chk("schema_files_found_in_dev", bool(bs._v2_schema_files()),
            [os.path.basename(p) for p in bs._v2_schema_files()])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("== test_store_v2_bootstrap: PASS=%d FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

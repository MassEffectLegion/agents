# -*- coding: utf-8 -*-
"""test_dispatcher_m4.py — приёмочные тесты M4 hive 0.8.0 (задача f32c37c9 / HR 377c53fb).

Сценарии:
  s1 self-heal схемы v5 (8 колонок + вьюха + engine_schema=5) на «сырой» v2-базе
  s2 per-thread Store: 4 задачи параллельно, каждая пишет 50 messages через СВОЙ Store,
     итог 200 строк, нет «database is locked», pool.count == 4 conns
  s3 parallel=false: store_factory=None — точный путь 0.7.1 (один общий Store, всё работает)
  s4 M3-retry: fail -> задача вернулась в 'new' c retry_after; после истечения окна взята снова
  s5 исчерпание: attempt == max_attempts -> финальный failed (task_retry до этого)
  s6 depends_on: B зависит от A -> B не берётся, пока A не done
  s7 reap attempt-лимит: lease истёк у attempt==max -> failed (не 'new')
  s8 sleep-gate: idle_sleep включён, очередь пуста -> sleep_until вызван, wake снимает
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STG = os.path.dirname(HERE)                       # staging_060
V05 = os.path.join(STG, "v05_dev")
sys.path.insert(0, V05)

import kg_queue                                    # noqa: E402
import kg_dispatcher                               # noqa: E402
from m4_store_pool import ThreadStorePool, ThreadStore        # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append((name, ok))
    print(("  PASS  " if ok else "  FAIL  ") + name + (("  [%s]" % detail) if detail else ""))
    return ok


def wait_until(fn, timeout=15.0, step=0.05):
    dl = time.monotonic() + timeout
    while time.monotonic() < dl:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(step)
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001
        return False


RAW_V2 = """
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS task_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, prompt TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'basic', status TEXT NOT NULL DEFAULT 'wait',
    priority INTEGER NOT NULL DEFAULT 5, scheduled_at TEXT, started_at TEXT, finished_at TEXT,
    session_id TEXT, level_opts TEXT NOT NULL DEFAULT '{}', max_cost_rub REAL,
    max_minutes INTEGER, cost_rub REAL NOT NULL DEFAULT 0, elapsed_sec INTEGER NOT NULL DEFAULT 0,
    close_confirmed INTEGER NOT NULL DEFAULT 0, result_tail TEXT, error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')));
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL REFERENCES task_queue(id),
    session_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')));
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT, title TEXT, task TEXT, model TEXT,
    workdirs TEXT, status TEXT, steps_used INTEGER, max_steps INTEGER, config_json TEXT);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, step INTEGER, role TEXT,
    content TEXT, reasoning TEXT, tool_calls TEXT, tool_call_id TEXT, name TEXT, model TEXT,
    finish_reason TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS worker_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL REFERENCES task_queue(id),
    role TEXT, slot INTEGER, model TEXT, prompt TEXT, status TEXT, result TEXT, error TEXT,
    session_id TEXT, created_at TEXT, started_at TEXT, finished_at TEXT);
CREATE INDEX IF NOT EXISTS idx_wj_task ON worker_jobs (task_id, status);
CREATE TABLE IF NOT EXISTS human_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, session_id TEXT,
    status TEXT NOT NULL DEFAULT 'wait', quest TEXT NOT NULL, human_response TEXT,
    kind TEXT NOT NULL DEFAULT 'question',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    answered_at TEXT);
CREATE TABLE IF NOT EXISTS lives (
    agent_name TEXT PRIMARY KEY, last_heartbeat_at TEXT NOT NULL,
    restart_count INTEGER NOT NULL DEFAULT 0, note TEXT);
CREATE VIEW IF NOT EXISTS v_next_runnable AS
SELECT id, title, level, priority, scheduled_at, session_id, level_opts FROM task_queue
WHERE status IN ('wait','new')
  AND (scheduled_at IS NULL OR scheduled_at <= strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
ORDER BY priority ASC, scheduled_at ASC NULLS FIRST, id ASC;
CREATE VIEW IF NOT EXISTS v_task_board AS
SELECT q.id, q.title, q.level, q.status, q.priority, q.scheduled_at, q.started_at,
       q.finished_at, q.close_confirmed, q.cost_rub, q.elapsed_sec,
       (SELECT COUNT(*) FROM task_runs r WHERE r.task_id = q.id) AS n_events,
       (SELECT COUNT(*) FROM worker_jobs w WHERE w.task_id = q.id AND w.status = 'running') AS n_workers
FROM task_queue q;
"""


def make_db(tag):
    tmp = os.path.join(tempfile.gettempdir(), "kg_m4_%s_%d.db" % (tag, time.time_ns() % 100000))
    for suffix in ("", "-wal", "-shm"):
        if os.path.isfile(tmp + suffix):
            os.remove(tmp + suffix)
    con = sqlite3.connect(tmp)
    con.executescript(RAW_V2)
    con.commit()
    con.close()
    return tmp


def db_one(db, sql, args=()):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    r = con.execute(sql, args).fetchone()
    con.close()
    return dict(r) if r is not None else None


def db_all(db, sql, args=()):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(sql, args).fetchall()]
    con.close()
    return rows


# ---------------------------------------------------------------- s1 self-heal
print("\n=== s1 self-heal схемы v5 ===")
db = make_db("s1")
q = kg_queue.Queue(db)
cols = {r["name"] for r in db_all(db, "PRAGMA table_info(task_queue)")}
need = {"worker_id", "lease_until", "attempt", "max_attempts", "role", "logic",
        "depends_on", "retry_after"}
check("s1a колонки v5 добавлены", need <= cols, str(sorted(need - cols)))
v5 = db_all(db, "SELECT name FROM sqlite_master WHERE type='view' AND name='v_next_runnable_v5'")
check("s1b вьюха v_next_runnable_v5", bool(v5))
mk = db_one(db, "SELECT value FROM schema_meta WHERE key='engine_schema'")
check("s1c engine_schema=5", mk is not None and mk["value"] == "5", str(mk))
q2 = kg_queue.Queue(db)          # повторный Queue — не падает (кэш _HEALED)
check("s1d повторный Queue безопасен", True)

# ---------------------------------------------------------------- s2 per-thread
print("\n=== s2 per-thread Store: 4 задачи x 50 записей ===")
db = make_db("s2")
q = kg_queue.Queue(db)
pool = ThreadStorePool(db)
tids = [q.enqueue("t%d" % i, "prompt", level="basic") for i in range(4)]


def loop_par(cfg, api, store, events, stop, task_id, budget, session_id, **kw):
    ident = threading.get_ident()

    class L:
        usage_total = None

        def run(self, prompt, session_id):
            for i in range(50):
                store.append_message(session_id, "user", content="%d:%d" % (ident, i))
            time.sleep(0.05)
            return "ok-%d" % ident
    return L()


disp = kg_dispatcher.Dispatcher(
    queue=q, store=pool, api_factory=None, max_parallel=4, worker_id="w-s2",
    lease_sec=300, level="basic", loop_factory=loop_par,
    store_factory=pool.acquire)
disp.start()
ok_term = wait_until(lambda: all(
    r["status"] in ("done", "failed", "canceled")
    for r in db_all(db, "SELECT status FROM task_queue")), 30)
check("s2a все 4 задачи терминальны", ok_term,
      str([r["status"] for r in db_all(db, "SELECT status FROM task_queue")]))
n = db_one(db, "SELECT COUNT(*) AS n FROM messages")["n"]
check("s2b 200 записей через 4 conn", n == 200, str(n))
errs = db_all(db, "SELECT error FROM task_queue WHERE error IS NOT NULL")
check("s2c нет ошибок/локов", not errs, str([e["error"][:60] for e in errs]))
st = pool.stats()
check("s2d pool создал 4 conn", st["conns_created"] >= 4, str(st))
disp.stop()

# ---------------------------------------------------------------- s3 parallel=false
print("\n=== s3 engine.parallel=false = точный путь 0.7.1 ===")
db = make_db("s3")
q = kg_queue.Queue(db)
shared_store = object()  # маркер: общий Store — store_factory НИКАК не влияет
pool3 = ThreadStorePool(db)
tids = [q.enqueue("t%d" % i, "prompt", level="basic") for i in range(2)]


def loop_ser(cfg, api, store, events, stop, task_id, budget, session_id, **kw):
    class L:
        usage_total = None

        def run(self, prompt, session_id):
            store.append_message(session_id, "user", content="x")
            return "ok"
    return L()


# parallel=false: store_factory=None (так делает _make_store_factory при engine.parallel=false);
# store = ОДИН общий ThreadStore — это ровно 0.7.1 (одно соединение + RLock в Store).
shared_store = ThreadStore(db)
disp = kg_dispatcher.Dispatcher(
    queue=q, store=shared_store, api_factory=None, max_parallel=1, worker_id="w-s3",
    lease_sec=300, level="basic", loop_factory=loop_ser, store_factory=None)
disp.start()
ok = wait_until(lambda: all(
    r["status"] in ("done", "failed", "canceled")
    for r in db_all(db, "SELECT status FROM task_queue")), 30)
check("s3a store_factory=None: путь 0.7.1 (все done через общий Store)", ok,
      str([r["status"] for r in db_all(db, "SELECT status FROM task_queue")]))
n3 = db_one(db, "SELECT COUNT(*) AS n FROM messages")["n"]
check("s3b обе задачи записали по 1 message через общий Store", n3 == 2, str(n3))
disp.stop()

# ---------------------------------------------------------------- s4/s5 M3-retry
print("\n=== s4/s5 M3-retry/backoff/исчерпание ===")
db = make_db("s45")
q = kg_queue.Queue(db)
tid = q.enqueue("retry-task", "p", level="basic")
row = q.claim_next("w-r", 300)
check("s4a claim: attempt=1", row and row["attempt"] == 1, str(row and row["attempt"]))
res = q.mark_failed(tid, "err-1")
check("s4b mark_failed -> retried", res.get("retried") is True, str(res))
check("s4c retry_after выставлен", db_one(db, "SELECT retry_after r FROM task_queue WHERE id=?",
                                          (tid,))["r"] is not None)
check("s4d статус new, attempt сохранён",
      db_one(db, "SELECT status s, attempt a FROM task_queue WHERE id=?", (tid,))
      == {"s": "new", "a": 1})
row = db_one(db, "SELECT * FROM task_queue WHERE id=?", (tid,))
claimable = db_all(db, "SELECT id FROM v_next_runnable_v5 WHERE id=?", (tid,))
check("s4e в v5-вьюху пока НЕ попадает (backoff-окно)", not claimable)
con = sqlite3.connect(db)
con.execute("UPDATE task_queue SET retry_after=? WHERE id=?", (kg_queue._iso(None), tid))
con.commit()
con.close()
row = q.claim_next("w-r", 300)
check("s4f после истечения окна повторный claim: attempt=2",
      row and row["attempt"] == 2, str(row and row["attempt"]))
q.finish(tid, "done", result_tail="ok")           # ручной финал (без retry)
# исчерпание: max_attempts=1, задача снова в работе, fail -> сразу failed
con = sqlite3.connect(db)
con.execute("UPDATE task_queue SET max_attempts=1, status='in_progress', worker_id='w-r', "
            "attempt=1 WHERE id=?", (tid,))
con.commit()
con.close()
res = q.mark_failed(tid, "err-final")
check("s5a исчерпание -> финальный failed", res.get("retried") is False and res.get("final"),
      str(res))
row = db_one(db, "SELECT status, error FROM task_queue WHERE id=?", (tid,))
check("s5b статус failed", row["status"] == "failed", str(row))

# ---------------------------------------------------------------- s6 depends_on
print("\n=== s6 depends_on гейт ===")
db = make_db("s6")
q = kg_queue.Queue(db)
tid_a = q.enqueue("A", "p", level="basic")
tid_b = q.enqueue("B", "p", level="basic")
con = sqlite3.connect(db)
con.execute("UPDATE task_queue SET depends_on=? WHERE id=?",
            (json.dumps([str(tid_a)]), tid_b))
con.commit()
con.close()
got = db_all(db, "SELECT id, title FROM v_next_runnable_v5")
titles = sorted(r["title"] for r in got)
check("s6a B заблокирован, A готов", titles == ["A"], str(titles))
con = sqlite3.connect(db)
con.execute("UPDATE task_queue SET status='done', finished_at=? WHERE id=?",
            (kg_queue.now(), tid_a))
con.commit()
con.close()
got = db_all(db, "SELECT id, title FROM v_next_runnable_v5")
titles = sorted(r["title"] for r in got)
check("s6b после done(A) B готов", titles == ["B"], str(titles))

# ---------------------------------------------------------------- s7 reap attempt-лимит
print("\n=== s7 reap: attempt>=max -> failed ===")
db = make_db("s7")
q = kg_queue.Queue(db)
tid = q.enqueue("lease-max", "p", level="basic")
q.claim_next("w-s7", 1)
time.sleep(2.5)   # lease 1с истёк (с запасом)
con = sqlite3.connect(db)
con.execute("UPDATE task_queue SET attempt=3, max_attempts=3 WHERE id=?", (tid,))
con.commit()
con.close()
reaped = q.reap_expired()
row = db_one(db, "SELECT status, error FROM task_queue WHERE id=?", (tid,))
check("s7a исчерпавшая задача не вернулась в new, а failed", row["status"] == "failed",
      str(row) + " reaped=%d" % len(reaped))
tid2 = q.enqueue("lease-ok", "p", level="basic")
q.claim_next("w-s7b", 1)
time.sleep(2.5)
reaped2 = q.reap_expired()
row2 = db_one(db, "SELECT status FROM task_queue WHERE id=?", (tid2,))
check("s7b обычная задача вернулась в new", row2["status"] == "new", str(row2))

# ---------------------------------------------------------------- s8 sleep-харнес
print("\n=== s8 sleep-харнес (open-work -> sleep -> wake) ===")
db = make_db("s8")
q = kg_queue.Queue(db)
tid = q.enqueue("sleep-task", "p", level="basic")
check("s8a открытая работа -> should_sleep=False", q.should_sleep() is False)
q.finish(tid, "done", result_tail="ok")
check("s8b пустая очередь -> should_sleep=True (можно спать)", q.should_sleep() is True)
res = q.sleep_until(1, reason="test idle")
check("s8c sleep_until ок", res.get("ok") is True, str(res))
check("s8d после sleep_until should_sleep=True (wake_at в будущем)", q.should_sleep() is True)
q.wake(need_work=True)
check("s8e wake -> should_sleep=False (need_work)", q.should_sleep() is False)
# диспетчерский _sleep_gate: engine_sleep=0/0 -> гейт всегда открыт (путь 0.7.1)
class LoopIdle:
    usage_total = None

    def __init__(self, *a, **k):
        pass

    def run(self, prompt, session_id):
        return "ok"
tid2 = q.enqueue("gate-task", "p", level="basic")
disp = kg_dispatcher.Dispatcher(
    queue=q, store=ThreadStore(db), api_factory=None, max_parallel=1, worker_id="w-s8",
    lease_sec=300, level="basic", loop_factory=LoopIdle,
    engine_sleep={"idle_minutes": 1, "sleep_minutes": 1}, tick_sec=0.1)
disp.start()
ok_gate = wait_until(lambda: db_one(db, "SELECT status s FROM task_queue WHERE id=?",
                                    (tid2,))["s"] == "done", 15)
check("s8f wake(need_work) -> диспетчер исполняет задачу (гейт не мешает)", ok_gate)
disp.stop()

# ---------------------------------------------------------------- итог
print("\n" + "=" * 60)
npass = sum(1 for _, ok in RESULTS if ok)
nfail = len(RESULTS) - npass
print("ИТОГО: %d/%d PASS, %d FAIL" % (npass, len(RESULTS), nfail))
sys.exit(0 if nfail == 0 else 1)

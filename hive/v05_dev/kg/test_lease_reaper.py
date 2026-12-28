"""test_lease_reaper.py — приёмка стадии M1 (lease/reaper/finish) для kg_queue.py.

Запуск:  python test_lease_reaper.py
Требования: только stdlib (sqlite3, threading, tempfile), без сети, tmp-файл БД.

Проверяет (критерии приёмки M1, спека 4077ddd8_final.md В.1 M1 / Б.7.3 п.2,8):
  (a) claim_next/claim_task ставят worker_id, lease_until, attempt=attempt+1;
  (b) reap_expired возвращает in_progress с истёкшим lease в 'new' + task_runs(kind='error',
      {"event":"lease_expired"}), сбрасывает worker_id/lease_until;
  (c) два claim_next из «двух потоков» -> задача достаётся РОВНО одному;
  (d) finish идемпотентен (второй вызов -> False), cancel -> 'canceled';
  (e) задачи с lease_until IS NULL (наследие 0.5.x) reaper НЕ трогает;
  (+) renew_lease: True владельцу, False чужому/после финала;
  (+) миграция v2->v3 идемпотентна (двойной прогон migrate_v2_to_v3.migrate).
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import kg_queue  # noqa: E402
import migrate_v2_to_v3  # noqa: E402

# ---------------------------------------------------------------------------
# Минимальная схема v2 (достаточно для kg_queue + контрольного списка миграции).
# Полная schema_v2.sql лежит в 4077ddd8_in/v05_dev/; здесь — самодостаточный срез,
# чтобы тест запускался без внешних файлов.
# ---------------------------------------------------------------------------
MINIMAL_V2_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT);
INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema_version','2');

CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, created_at TEXT);
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS tool_events (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS usage (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, tokens INTEGER);
CREATE TABLE IF NOT EXISTS rag_chunks (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT);
CREATE TABLE IF NOT EXISTS rag_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT);
CREATE TABLE IF NOT EXISTS artifacts (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT);
CREATE TABLE IF NOT EXISTS tool_profiles (name TEXT PRIMARY KEY, tools TEXT);
CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tools_pending (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
CREATE TABLE IF NOT EXISTS checkpoints (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, task_id INTEGER);

CREATE TABLE IF NOT EXISTS task_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'basic' CHECK (level IN ('basic','mid','high')),
    status TEXT NOT NULL DEFAULT 'wait'
        CHECK (status IN ('wait','new','in_progress','waiting_human','need_confirm_close','done','failed','canceled')),
    priority INTEGER NOT NULL DEFAULT 5,
    scheduled_at TEXT,
    started_at TEXT, finished_at TEXT,
    session_id TEXT,
    level_opts TEXT NOT NULL DEFAULT '{}',
    max_cost_rub REAL, max_minutes INTEGER,
    cost_rub REAL NOT NULL DEFAULT 0, elapsed_sec INTEGER NOT NULL DEFAULT 0,
    close_confirmed INTEGER NOT NULL DEFAULT 0,
    result_tail TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_tq_claim ON task_queue (status, priority, scheduled_at);

CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task_queue(id) ON DELETE CASCADE,
    session_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('start','tool','question','answer','info','error','finish','sleep','wakeup','budget')),
    payload TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_tr_task ON task_runs (task_id, id);

CREATE TABLE IF NOT EXISTS human_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL,
    session_id TEXT,
    status TEXT NOT NULL DEFAULT 'wait' CHECK (status IN ('wait','new','answered','done','canceled')),
    quest TEXT NOT NULL,
    human_response TEXT,
    kind TEXT NOT NULL DEFAULT 'question' CHECK (kind IN ('question','confirm_close','permission','info')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    answered_at TEXT
);

CREATE TABLE IF NOT EXISTS coordination (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL DEFAULT 'main',
    topic TEXT NOT NULL,
    action TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);

CREATE TABLE IF NOT EXISTS lives (
    agent_name TEXT PRIMARY KEY,
    last_heartbeat_at TEXT NOT NULL,
    restart_count INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
CREATE TABLE IF NOT EXISTS sleep_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    sleeping INTEGER NOT NULL DEFAULT 0,
    wake_at TEXT,
    need_work INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
INSERT OR IGNORE INTO sleep_state (id) VALUES (1);

CREATE TABLE IF NOT EXISTS worker_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    prompt TEXT,
    status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','running','done','failed','canceled')),
    result TEXT, error TEXT,
    session_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    started_at TEXT, finished_at TEXT
);

CREATE VIEW IF NOT EXISTS v_task_board AS
SELECT q.id, q.title, q.level, q.status, q.priority, q.scheduled_at, q.started_at, q.finished_at,
       q.close_confirmed, q.cost_rub, q.elapsed_sec,
       (SELECT COUNT(*) FROM task_runs r WHERE r.task_id = q.id) AS n_events,
       (SELECT COUNT(*) FROM human_request h WHERE h.task_id = q.id AND h.status IN ('wait','new')) AS n_questions,
       (SELECT COUNT(*) FROM worker_jobs w WHERE w.task_id = q.id AND w.status = 'running') AS n_workers
FROM task_queue q;

CREATE VIEW IF NOT EXISTS v_next_runnable AS
SELECT id, title, level, priority, scheduled_at, session_id, level_opts
FROM task_queue
WHERE status IN ('wait','new')
  AND (scheduled_at IS NULL OR scheduled_at <= strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
ORDER BY priority ASC, scheduled_at ASC NULLS FIRST, id ASC;
"""


# ---------------------------------------------------------------------------
# Мини-фреймворк (без pytest)
# ---------------------------------------------------------------------------
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(cond), detail))
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))


def make_db(path: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(MINIMAL_V2_SQL)
        con.commit()
    finally:
        con.close()


def q(db: str, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="kg_m1_test_")
    db = os.path.join(tmpdir, "hive.db")
    make_db(db)

    # --- 0. миграция v2 -> v3 (идемпотентность) ---------------------------
    print("\n[0] migrate v2 -> v3 (идемпотентность)")
    r1 = migrate_v2_to_v3.migrate(db, make_backup=False)
    r2 = migrate_v2_to_v3.migrate(db, make_backup=False)
    check("migrate: первый прогон добавил колонки", r1.get("ok") and not r1.get("skipped")
          and set(r1.get("added_columns", [])) == {"worker_id", "lease_until", "attempt", "max_attempts"},
          f"added={r1.get('added_columns')}")
    check("migrate: engine_events создана", "engine_events" in r1.get("created", []),
          f"created={r1.get('created')}")
    check("migrate: второй прогон skipped (идемпотентно)", bool(r2.get("skipped")),
          f"skipped={r2.get('skipped')} v={r2.get('version_after')}")
    check("migrate: schema_version=3", r1.get("version_after") == 3, f"v={r1.get('version_after')}")
    cols = {r[1] for r in q(db, "PRAGMA table_info(task_queue)")}
    check("migrate: колонки на месте", {"worker_id", "lease_until", "attempt", "max_attempts"} <= cols)

    Q = kg_queue.Queue(db, agent="test_agent")

    # --- (a) claim ставит worker_id / lease_until / attempt ---------------
    print("\n[a] claim_next / claim_task: worker_id, lease_until, attempt+1")
    t1 = Q.enqueue("t1", "prompt 1", level="basic", priority=1)
    task = Q.claim_next(worker_id="w-1", lease_sec=300)
    check("claim_next вернул задачу", task is not None and task["id"] == t1)
    check("claim_next: status=in_progress", task["status"] == "in_progress", task["status"])
    check("claim_next: worker_id=w-1", task["worker_id"] == "w-1", str(task["worker_id"]))
    check("claim_next: attempt=1", task["attempt"] == 1, str(task["attempt"]))
    check("claim_next: lease_until заполнен и в формате ISO UTC",
          bool(task["lease_until"]) and task["lease_until"].endswith("+00:00")
          and len(task["lease_until"]) == 25, str(task["lease_until"]))
    check("claim_next: lease_until > now()", task["lease_until"] > kg_queue.now(),
          f"{task['lease_until']} > {kg_queue.now()}")
    check("claim_next: started_at проставлен", bool(task["started_at"]))
    runs = q(db, "SELECT kind,payload FROM task_runs WHERE task_id=? ORDER BY id", (t1,))
    check("claim_next: task_runs(kind='start', event='claim')",
          any(r["kind"] == "start" and '"event": "claim"' in r["payload"] for r in runs),
          f"n_runs={len(runs)}")
    check("claim_next: engine_events(kind='claim')",
          len(q(db, "SELECT 1 FROM engine_events WHERE task_id=? AND kind='claim'", (t1,))) == 1)

    # claim_task по конкретному id
    t2 = Q.enqueue("t2", "prompt 2", level="basic", priority=5)
    task2 = Q.claim_task(t2, worker_id="w-2", lease_sec=120)
    check("claim_task: взял конкретную задачу", task2 is not None and task2["id"] == t2)
    check("claim_task: worker_id/attempt", task2["worker_id"] == "w-2" and task2["attempt"] == 1)
    check("claim_task: повторный claim той же задачи -> None",
          Q.claim_task(t2, worker_id="w-3") is None)

    # --- renew_lease ------------------------------------------------------
    print("\n[+] renew_lease")
    old_lease = task2["lease_until"]
    time.sleep(1.1)
    check("renew_lease: чужой worker -> False", Q.renew_lease(t2, worker_id="w-3") is False)
    check("renew_lease: владелец -> True", Q.renew_lease(t2, worker_id="w-2", lease_sec=600) is True)
    new_lease = q(db, "SELECT lease_until FROM task_queue WHERE id=?", (t2,))[0]["lease_until"]
    check("renew_lease: lease_until продлён", new_lease > old_lease, f"{old_lease} -> {new_lease}")

    # --- (b) reap_expired -------------------------------------------------
    print("\n[b] reap_expired: истёкший lease -> new + task_runs(kind='error')")
    t3 = Q.enqueue("t3", "prompt 3", level="basic", priority=1)
    dead = Q.claim_next(worker_id="w-dead", lease_sec=-5)   # lease в прошлом
    check("reap: подготовлена задача с истёкшим lease", dead is not None and dead["id"] == t3,
          f"id={dead['id'] if dead else None}")
    reaped = Q.reap_expired()
    check("reap: снята ровно 1 задача", len(reaped) == 1 and reaped[0]["id"] == t3,
          f"reaped={[r['id'] for r in reaped]}")
    row = q(db, "SELECT status,worker_id,lease_until,attempt FROM task_queue WHERE id=?", (t3,))[0]
    check("reap: status='new'", row["status"] == "new", row["status"])
    check("reap: worker_id=NULL", row["worker_id"] is None, str(row["worker_id"]))
    check("reap: lease_until=NULL", row["lease_until"] is None, str(row["lease_until"]))
    check("reap: attempt сохранён (1)", row["attempt"] == 1, str(row["attempt"]))
    errs = q(db, "SELECT payload FROM task_runs WHERE task_id=? AND kind='error'", (t3,))
    check("reap: task_runs(kind='error', event='lease_expired')",
          any('"event": "lease_expired"' in e["payload"] for e in errs), f"n={len(errs)}")
    check("reap: payload содержит worker_id/lease_until/attempt",
          any(all(k in e["payload"] for k in ("worker_id", "lease_until", "attempt")) for e in errs))
    check("reap: повторный вызов ничего не снимает", Q.reap_expired() == [])
    check("reap: задача снова доступна для claim",
          (Q.claim_next(worker_id="w-new", lease_sec=300) or {}).get("id") == t3)

    # --- (e) lease_until IS NULL (наследие 0.5.x) reaper НЕ трогает --------
    print("\n[e] lease_until IS NULL (наследие 0.5.x) — reaper не трогает")
    t4 = Q.enqueue("t4-legacy", "prompt 4", level="basic", priority=9)
    con = sqlite3.connect(db)
    con.execute("UPDATE task_queue SET status='in_progress', worker_id=NULL, lease_until=NULL, "
                "started_at=? WHERE id=?", (kg_queue.now(), t4))
    con.commit()
    con.close()
    reaped2 = Q.reap_expired()
    check("reap: legacy-задача НЕ снята", all(r["id"] != t4 for r in reaped2),
          f"reaped={[r['id'] for r in reaped2]}")
    row4 = q(db, "SELECT status,lease_until FROM task_queue WHERE id=?", (t4,))[0]
    check("reap: legacy-задача осталась in_progress", row4["status"] == "in_progress", row4["status"])

    # --- (d) finish идемпотентен, cancel -> canceled ----------------------
    print("\n[d] finish идемпотентен; cancel -> canceled")
    t5 = Q.enqueue("t5", "prompt 5", level="basic", priority=1)
    Q.claim_next(worker_id="w-5", lease_sec=300)
    ok1 = Q.finish(t5, "done", result_tail="итог задачи", note={"by": "test"})
    ok2 = Q.finish(t5, "failed", error="повторный финал не должен пройти")
    check("finish: первый вызов -> True", ok1 is True)
    check("finish: второй вызов -> False (идемпотентность)", ok2 is False)
    row5 = q(db, "SELECT status,result_tail,error,finished_at,worker_id,lease_until,close_confirmed "
                 "FROM task_queue WHERE id=?", (t5,))[0]
    check("finish: status остался 'done'", row5["status"] == "done", row5["status"])
    check("finish: result_tail записан", row5["result_tail"] == "итог задачи", str(row5["result_tail"]))
    check("finish: error не затёрт", row5["error"] is None, str(row5["error"]))
    check("finish: finished_at проставлен", bool(row5["finished_at"]))
    check("finish: lease_until/worker_id сброшены",
          row5["lease_until"] is None and row5["worker_id"] is None)
    check("finish: close_confirmed НЕ тронут (гейт человека)",
          row5["close_confirmed"] == 0, str(row5["close_confirmed"]))
    check("finish: task_runs(kind='finish')",
          len(q(db, "SELECT 1 FROM task_runs WHERE task_id=? AND kind='finish'", (t5,))) == 1)
    check("finish: renew_lease после финала -> False", Q.renew_lease(t5, worker_id="w-5") is False)

    t6 = Q.enqueue("t6", "prompt 6", level="basic", priority=1)
    Q.claim_next(worker_id="w-6", lease_sec=300)
    check("cancel: -> True", Q.cancel(t6, reason="отменено человеком") is True)
    row6 = q(db, "SELECT status,error,finished_at FROM task_queue WHERE id=?", (t6,))[0]
    check("cancel: status='canceled'", row6["status"] == "canceled", row6["status"])
    check("cancel: error=reason", row6["error"] == "отменено человеком", str(row6["error"]))
    check("cancel: coordination-заметка записана",
          len(q(db, "SELECT 1 FROM coordination WHERE topic=? AND action='cancel'", (f"task:{t6}",))) == 1)
    check("cancel: повторный cancel -> False", Q.cancel(t6, reason="ещё раз") is False)
    check("cancel: терминальная задача не отменяется (done)",
          Q.cancel(t5, reason="нельзя") is False)

    # fail() — backward-compat обёртка
    t7 = Q.enqueue("t7", "prompt 7", level="basic", priority=1)
    Q.claim_next(worker_id="w-7", lease_sec=300)
    Q.fail(t7, "boom")
    row7 = q(db, "SELECT status,error FROM task_queue WHERE id=?", (t7,))[0]
    check("fail(): status='failed' + error", row7["status"] == "failed" and row7["error"] == "boom",
          f"{row7['status']}/{row7['error']}")

    # --- (c) два потока: задача ровно одному ------------------------------
    print("\n[c] два claim_next из двух потоков -> задача ровно одному")
    # чистим очередь от незавершённых, чтобы гонка была за одну задачу
    con = sqlite3.connect(db)
    con.execute("UPDATE task_queue SET status='canceled' WHERE status IN ('wait','new','in_progress')")
    con.commit()
    con.close()
    t8 = Q.enqueue("t8-race", "prompt race", level="basic", priority=1)
    barrier = threading.Barrier(2)
    got: list[dict | None] = [None, None]
    errs_t: list[str] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            got[idx] = Q.claim_next(worker_id=f"race-{idx}", lease_sec=300)
        except Exception as exc:  # noqa: BLE001
            errs_t.append(f"{idx}:{exc!r}")

    th = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in th:
        t.start()
    for t in th:
        t.join(timeout=15)
    winners = [g for g in got if g is not None]
    check("race: без исключений в потоках", not errs_t, "; ".join(errs_t)[:200])
    check("race: задачу получил РОВНО один поток", len(winners) == 1,
          f"winners={[w['id'] for w in winners]}")
    check("race: это именно t8", bool(winners) and winners[0]["id"] == t8)
    check("race: attempt=1 (не 2)", bool(winners) and winners[0]["attempt"] == 1,
          str(winners[0]["attempt"]) if winners else "-")
    check("race: в БД ровно один claim-лог",
          len(q(db, "SELECT 1 FROM task_runs WHERE task_id=? AND kind='start'", (t8,))) == 1)

    # --- итог -------------------------------------------------------------
    failed = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 70)
    print(f"ИТОГО: {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS, {len(failed)} FAIL")
    if failed:
        for name, _, detail in failed:
            print("  FAILED:", name, detail)
    print("db:", db)
    print("=" * 70)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

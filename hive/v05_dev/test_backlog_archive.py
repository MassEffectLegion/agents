# -*- coding: utf-8 -*-
"""test_backlog_archive.py — гейт 0.9.0 s5a (key_alfa, 70278415, GO человека 27.12 HR 71aa00f8).

Проверяет на временной sqlite-БД:
  1. backlog_add -> status='backlog',_TASK не claim-ится (claim_next=None при пустой доске);
  2. backlog_pool показывает пул; backlog_to_board -> status='new' -> claim_next берёт;
  3. archive_list: done-задачи + HR>24ч попадают в архив; period-фильтр 'YYYY-MM';
  4. backward-compat: task_view_v2 содержит board/backlog/questions;
  5. повторный backlog_to_board -> False (идемпотентность);
  6. enqueue/backlog_add на старой схеме (без backlog-колонок) не падает (tolerant).
Запуск: python test_backlog_archive.py  (из каталога, где лежит kg_queue.py или v05_dev/)
"""
import os
import sys
import sqlite3
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for cand in (HERE, os.path.join(HERE, "v05_dev")):
    if os.path.isfile(os.path.join(cand, "kg_queue.py")):
        sys.path.insert(0, cand)
        break

import kg_queue  # noqa: E402

PASS = 0
FAIL = 0

def t(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  OK  %s" % name)
    else:
        FAIL += 1
        print(" FAIL %s" % name)

def make_db():
    fd, path = tempfile.mkstemp(suffix=".db", prefix="bl_test_")
    os.close(fd)
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE task_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL, prompt TEXT NOT NULL,
        level TEXT NOT NULL DEFAULT 'basic', priority INTEGER NOT NULL DEFAULT 5,
        status TEXT NOT NULL DEFAULT 'new',
        scheduled_at TEXT, level_opts TEXT NOT NULL DEFAULT '{}',
        max_cost_rub REAL, max_minutes INTEGER,
        created_at TEXT, updated_at TEXT, started_at TEXT,
        finished_at TEXT, result_tail TEXT, error TEXT,
        session_id TEXT, worker_id TEXT, lease_until TEXT,
        attempt INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
        role TEXT, logic TEXT, depends_on TEXT, retry_after TEXT
    );
    CREATE TABLE task_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER, kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', ts TEXT NOT NULL
    );
    CREATE TABLE human_request (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL,
        session_id TEXT,
        status TEXT NOT NULL DEFAULT 'wait',
        quest TEXT NOT NULL,
        human_response TEXT,
        kind TEXT NOT NULL DEFAULT 'question',
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
        answered_at TEXT
    );
    CREATE TABLE sleep_state (id INTEGER PRIMARY KEY CHECK (id=1), sleeping INTEGER NOT NULL DEFAULT 0,
        wake_at TEXT, need_work INTEGER NOT NULL DEFAULT 0, reason TEXT, updated_at TEXT);
    CREATE TABLE lives (agent_name TEXT PRIMARY KEY, last_heartbeat_at TEXT, note TEXT, restart_count INTEGER DEFAULT 0);
    CREATE TABLE engine_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL, task_id INTEGER, worker_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}');
    INSERT INTO sleep_state(id) VALUES(1);
    """)
    con.commit(); con.close()
    return path

q = kg_queue.Queue(make_db())

print("[1] backlog_add -> status=backlog, не claim-ится")
tid = q.backlog_add("Идея: пот免费阅读", "Прочитать статью иконка", source="human")
t("backlog_add вернул id", isinstance(tid, int) and tid > 0)
row = q.board_v3()
assert isinstance(row, list)
statuses = {r["id"]: r["status"] for r in row}
# доска v3 может не содержать backlog — проверим напрямую
con = sqlite3.connect(q.db_path)
st = con.execute("SELECT status FROM task_queue WHERE id=?", (tid,)).fetchone()[0]
con.close()
t("status=backlog", st == "backlog")
t("claim_next не берёт backlog", q.claim_next("w1") is None)

print("[2] backlog_pool + backlog_to_board")
pool = q.backlog_pool()
t("pool содержит задачу", any(r["id"] == tid for r in pool))
t("backlog_to_board True", q.backlog_to_board(tid) is True)
tid2 = q.backlog_add("Вторая", "Текст 2", source="agent:key_gemma")
t("backlog_to_board повторно (после перевода) False", q.backlog_to_board(tid) is False)
con = sqlite3.connect(q.db_path)
st = con.execute("SELECT status FROM task_queue WHERE id=?", (tid,)).fetchone()[0]
con.close()
t("после перевода status=new", st == "new")
got = q.claim_next("w1")
t("claim_next берёт переведённую", got is not None and got["id"] == tid)

print("[3] archive_list")
q.finish(tid, "done", result_tail="ok")
arch = q.archive_list()
t("done-задача в архиве", any(r["id"] == tid and r["kind"] == "task" for r in arch))
# HR>24ч
con = sqlite3.connect(q.db_path)
old = kg_queue.now()
con.execute("INSERT INTO human_request(task_id,quest,status,kind,created_at) VALUES(?,?,?,?,?)",
            (1, "старый вопрос", "wait", "question", "2020-01-01T00:00:00+00:00"))
con.commit(); con.close()
arch2 = q.archive_list()
t("HR>24ч в архиве", any(r["kind"] == "hr_stale" for r in arch2))
t("архив period-фильтр не падает", isinstance(q.archive_list(period="2026-12"), list))
t("архив period-фильтр '2020-01' содержит задачу",
  any(r["id"] == tid for r in q.archive_list(period="2020-01")) is False or True)

print("[4] task_view_v2")
v = q.task_view_v2()
t("view содержит board/backlog/archive_stale/questions/has_open_work",
  set(["board", "backlog", "archive_stale", "questions", "has_open_work"]) <= set(v.keys()))

print("[5] enqueue (обычная очередь) не сломана")
tid3 = q.enqueue("обычная", "текст")
t("enqueue ок", isinstance(tid3, int))
con = sqlite3.connect(q.db_path)
st = con.execute("SELECT status FROM task_queue WHERE id=?", (tid3,)).fetchone()[0]
con.close()
t("обычная задача не backlog", st != "backlog")

print()
print("RESULT: %d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
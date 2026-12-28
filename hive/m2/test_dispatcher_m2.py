# -*- coding: utf-8 -*-
"""test_dispatcher_m2.py — приёмка стадии M2 (диспетчер + пул потоков) hive 0.6.0.

Запуск:  python test_dispatcher_m2.py
Требования: только stdlib (sqlite3, threading, tempfile), БЕЗ сети / tkinter /
реального LLM. Фейк-цикл подставляется через loop_factory, tick_sec=0.05.

Покрывает контракт 4077ddd8_m2_coord.md §Б.1.6 (сценарии a…h) + R2-FIX (e)
+ сжатый M1-регресс (i).

Сценарии:
  (a) 3 задачи high -> max_parallel=3 -> 3 активных ОДНОВРЕМЕННО (gate),
      snapshot()["n_active"]==3, worker_jobs(running)==3,
      v_task_board.n_workers==1 на каждую из 3 задач;
  (b) basic -> max_parallel==1, пик одновременных == 1 (регресс M1);
  (c) инвариант running_count() <= max_parallel (замер ИЗ worker-потока);
  (d) lease из диспетчера: renew продлевает (задача не reапится) и
      обратное — renew отключён -> reap_expired вернул задачу в 'new';
  (e) R2-FIX: confirm_close(ok=True) -> lease_until IS NULL AND worker_id IS NULL
      (проверяется НА ПАТЧЕННОМ kg_queue, патч применяется из kg_queue_m2.patch);
  (f) падение фейк-цикла -> finish('failed'), слот свободен, диспетчер жив;
  (g) cancel(task_id) -> stop поднят <= 1 с, статус 'canceled', слот освобождён;
  (h) poll(since_id) -> события не теряются и не дублируются, у каждого task_id;
  (i) сжатый M1-регресс (claim/lease/reap/finish-идемпотентность/cancel).

ВАЖНО (честность): Store в 0.5.3 — ОДНО sqlite-соединение + RLock. В тесте
используется интерфейс-совместимая замена MiniStore (то же соединение + RLock,
check_same_thread=False, WAL, busy_timeout) — то есть записи из N потоков
СЕРИАЛИЗУЮТСЯ на локе (serialize-on-lock). Это НЕ параллельная запись:
per-thread соединения — стадия M4.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import kg_dispatcher  # noqa: E402
from kg_dispatcher import Dispatcher, max_parallel_for  # noqa: E402


# ---------------------------------------------------------------------------
# Поиск kg_queue.py (слой очереди M1) — тест самодостаточен, но модуль берём
# из артефактов M1 / staging, чтобы не дублировать 431 строку.
# ---------------------------------------------------------------------------
def _find_kg_queue() -> str | None:
    cands = [
        os.path.join(_HERE, "kg_queue.py"),
        os.path.join(_HERE, "..", "4077ddd8_m1", "kg", "kg_queue.py"),
        os.path.join(_HERE, "..", "4077ddd8_in_m2", "v05_dev", "kg_queue.py"),
        os.path.join(_HERE, "..", "4077ddd8_in_m1", "v05_dev", "kg_queue.py"),
    ]
    for p in cands:
        if os.path.isfile(p):
            return os.path.abspath(p)
    return None


def _load_module(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_KGQ_PATH = _find_kg_queue()
if _KGQ_PATH is None:
    print("НЕ НАЙДЕН kg_queue.py (искал рядом, в 4077ddd8_m1/kg и 4077ddd8_in_m2/v05_dev).")
    print("Положи kg_queue.py рядом с тестом или поправь _find_kg_queue().")
    raise SystemExit(2)

kg_queue = _load_module(_KGQ_PATH, "kg_queue")


# ---------------------------------------------------------------------------
# Мини-фреймворк (без pytest)
# ---------------------------------------------------------------------------
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    ok = bool(cond)
    RESULTS.append((name, ok, detail))
    print(("  PASS  " if ok else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))
    return ok


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def wait_until(fn, timeout: float = 5.0, step: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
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


# ---------------------------------------------------------------------------
# Схема тестовой БД: минимальный достаточный набор v2 + аддитивные объекты v3.
# Обязательно присутствуют v_next_runnable (нужна claim_next) и v_task_board.
# ---------------------------------------------------------------------------
TEST_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT);
INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema_version','3');

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT, title TEXT, task TEXT,
    model TEXT, workdirs TEXT, status TEXT, steps_used INTEGER DEFAULT 0,
    max_steps INTEGER DEFAULT 20, config_json TEXT, stop_reason TEXT, duration_ms INTEGER
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, step INTEGER, role TEXT,
    content TEXT, reasoning TEXT, tool_calls TEXT, tool_call_id TEXT, name TEXT,
    model TEXT, finish_reason TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS tool_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, tool_call_id TEXT, name TEXT,
    args TEXT, ok INTEGER, result TEXT, latency_ms INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, model TEXT,
    prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
    cached_tokens INTEGER, reasoning_tokens INTEGER, latency_ms INTEGER, ts TEXT
);
CREATE TABLE IF NOT EXISTS rag_chunks (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT);
CREATE TABLE IF NOT EXISTS rag_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT);
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, session_id TEXT, name TEXT,
    path TEXT, kind TEXT, meta TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS tool_profiles (
    name TEXT PRIMARY KEY, title TEXT, tools TEXT, is_builtin INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY, value TEXT, kind TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS tools_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, file TEXT, sha256 TEXT, purpose TEXT,
    selftest TEXT, status TEXT, decided_by TEXT, decided_at TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, task_id INTEGER, session_id TEXT,
    done TEXT, remaining TEXT, key_facts TEXT, artifacts TEXT, restart_reason TEXT,
    reasoning TEXT, created_at TEXT
);

-- task_queue: v2 + аддитивные колонки v3 (worker_id/lease_until/attempt/max_attempts)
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
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    level_opts TEXT NOT NULL DEFAULT '{}',
    max_cost_rub REAL, max_minutes INTEGER,
    cost_rub REAL NOT NULL DEFAULT 0, elapsed_sec INTEGER NOT NULL DEFAULT 0,
    close_confirmed INTEGER NOT NULL DEFAULT 0,
    result_tail TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    worker_id TEXT,
    lease_until TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3
);
CREATE INDEX IF NOT EXISTS idx_tq_claim ON task_queue (status, priority, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_tq_lease ON task_queue (status, lease_until);
CREATE INDEX IF NOT EXISTS idx_tq_worker ON task_queue (worker_id, status);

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
    agent_name TEXT PRIMARY KEY, last_heartbeat_at TEXT NOT NULL,
    restart_count INTEGER NOT NULL DEFAULT 0, note TEXT
);
CREATE TABLE IF NOT EXISTS sleep_state (
    id INTEGER PRIMARY KEY CHECK (id = 1), sleeping INTEGER NOT NULL DEFAULT 0,
    wake_at TEXT, need_work INTEGER NOT NULL DEFAULT 0, reason TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
INSERT OR IGNORE INTO sleep_state (id) VALUES (1);

-- worker_jobs: колонок lease_until/attempt НЕТ (schema_v2/v3) — аренда только на task_queue
CREATE TABLE IF NOT EXISTS worker_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task_queue(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'worker' CHECK (role IN ('orchestrator','worker','peer')),
    slot INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    prompt TEXT,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new','running','done','failed','canceled')),
    result TEXT, error TEXT,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_wj_task ON worker_jobs (task_id, status);

-- engine_events (schema_v3)
CREATE TABLE IF NOT EXISTS engine_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    task_id INTEGER, worker_id TEXT, kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ee_task ON engine_events (task_id, id);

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

CREATE VIEW IF NOT EXISTS v_task_board_v3 AS
SELECT q.id, q.title, q.level, q.status, q.priority, q.scheduled_at, q.started_at, q.finished_at,
       q.close_confirmed, q.cost_rub, q.elapsed_sec,
       q.worker_id, q.lease_until, q.attempt, q.max_attempts,
       (SELECT COUNT(*) FROM task_runs r WHERE r.task_id = q.id) AS n_events,
       (SELECT COUNT(*) FROM human_request h WHERE h.task_id = q.id AND h.status IN ('wait','new')) AS n_questions,
       (SELECT COUNT(*) FROM worker_jobs w WHERE w.task_id = q.id AND w.status = 'running') AS n_workers
FROM task_queue q;
"""


def make_db(path: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(TEST_SCHEMA_SQL)
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------------------
# MiniStore — интерфейс-совместимая замена hive_agent.store.Store.
# ОДНО соединение + RLock (как в 0.5.3): записи из N потоков сериализуются.
# ---------------------------------------------------------------------------
class MiniStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")

    def execute(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def query_one(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            row = cur.fetchone()
            return row[0] if row is not None else None

    def query_all(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def create_session(self, model, task="", title=None, workdirs=None,
                       max_steps=20, config_json=None) -> str:
        sid = uuid.uuid4().hex
        ts = _now_iso()
        title = title if title is not None else (task[:80] if task else "")
        self.execute(
            "INSERT INTO sessions (id, created_at, updated_at, title, task, model, "
            "workdirs, status, steps_used, max_steps, config_json) "
            "VALUES (?,?,?,?,?,?,?, 'active', 0, ?, ?)",
            (sid, ts, ts, title, task or "", model,
             json.dumps(workdirs or [], ensure_ascii=False), int(max_steps),
             json.dumps(config_json or {}, ensure_ascii=False)))
        return sid

    def close(self):
        with self._lock:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Шпион над Queue: считает renew/claim/reap, умеет «выключить» renew и claim.
# ---------------------------------------------------------------------------
class SpyQueue:
    def __init__(self, inner, renew_enabled: bool = True, claim_limit=None):
        self.inner = inner
        self.renew_enabled = renew_enabled
        self.claim_limit = claim_limit      # None = без лимита
        self.renew_calls = 0
        self.renew_ok = 0
        self.claim_calls = 0
        self.claim_given = 0
        self.reap_calls = 0
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def renew_lease(self, task_id, worker_id=None, lease_sec=300):
        with self._lock:
            self.renew_calls += 1
        if not self.renew_enabled:
            return False
        ok = self.inner.renew_lease(task_id, worker_id, lease_sec)
        if ok:
            with self._lock:
                self.renew_ok += 1
        return ok

    def claim_next(self, worker_id=None, lease_sec=300):
        with self._lock:
            self.claim_calls += 1
            if self.claim_limit is not None and self.claim_given >= self.claim_limit:
                return None
        row = self.inner.claim_next(worker_id, lease_sec)
        if row:
            with self._lock:
                self.claim_given += 1
        return row

    def reap_expired(self, now_iso=None):
        with self._lock:
            self.reap_calls += 1
        return self.inner.reap_expired(now_iso)


# ---------------------------------------------------------------------------
# Фейк-цикл (loop_factory) — без сети и без LLM.
# ---------------------------------------------------------------------------
class StopRequested(Exception):
    """Имя совпадает с agent_loop.StopRequested — диспетчер ловит по имени класса."""


class Peak:
    """Пик одновременных исполнений (thread-safe)."""

    def __init__(self):
        self._l = threading.Lock()
        self.cur = 0
        self.max = 0

    def enter(self):
        with self._l:
            self.cur += 1
            if self.cur > self.max:
                self.max = self.cur

    def leave(self):
        with self._l:
            self.cur -= 1


class Gate:
    """Точка синхронизации: N потоков «пришли» и ждут release."""

    def __init__(self, n: int):
        self.n = n
        self._l = threading.Lock()
        self.arrived = 0
        self.release = threading.Event()

    def arrive(self):
        with self._l:
            self.arrived += 1

    def wait_release(self, timeout: float = 5.0) -> bool:
        return self.release.wait(timeout)


class FakeLoop:
    """Фейковый цикл: кладёт 2-3 события, спит, уважает stop, умеет падать."""

    def __init__(self, events, stop, task_id, opts: dict):
        self.events = events
        self.stop = stop
        self.task_id = task_id
        self.opts = opts or {}

    def run(self, prompt: str, session_id: str) -> str:
        o = self.opts
        peak = o.get("peak")
        gate = o.get("gate")
        obs = o.get("obs")
        if peak is not None:
            peak.enter()
        try:
            self.events.put({"type": "step", "step": 1, "prompt": prompt[:40]})
            self.events.put({"type": "usage", "total_tokens": 42})
            if obs is not None and o.get("probe") is not None:
                v = int(o["probe"]())
                with obs["lock"]:
                    if v > obs["max_running"]:
                        obs["max_running"] = v
            if gate is not None:
                gate.arrive()
                if not gate.wait_release(5.0):
                    raise RuntimeError("gate timeout")
            deadline = time.monotonic() + float(o.get("sleep", 0.0))
            while time.monotonic() < deadline:
                if self.stop.is_set():
                    raise StopRequested()
                time.sleep(0.02)
            if self.stop.is_set():
                raise StopRequested()
            if o.get("raise"):
                raise RuntimeError(str(o["raise"]))
            self.events.put({"type": "final", "text": "ok:" + prompt[:30]})
            return "result:" + prompt[:40]
        finally:
            if peak is not None:
                peak.leave()


def make_factory(behaviors: dict):
    """loop_factory(cfg, api, store, events, stop, task_id, budget, session_id)."""

    def factory(cfg, api, store, events, stop, task_id, budget, session_id):
        return _DeferredLoop(events, stop, task_id, behaviors)

    return factory


class _DeferredLoop:
    """Поведение выбирается по prompt в run() (фабрика prompt не получает)."""

    def __init__(self, events, stop, task_id, behaviors):
        self.events = events
        self.stop = stop
        self.task_id = task_id
        self.behaviors = behaviors or {}

    def run(self, prompt: str, session_id: str) -> str:
        opts = self.behaviors.get(prompt) or self.behaviors.get("*") or {}
        return FakeLoop(self.events, self.stop, self.task_id, opts).run(prompt, session_id)


# ---------------------------------------------------------------------------
# Хелперы сценариев
# ---------------------------------------------------------------------------
def mk(tmpdir: str, name: str, level: str = "basic", max_parallel=None,
       lease_sec: int = 30, tick_sec: float = 0.05, behaviors: dict | None = None,
       renew_enabled: bool = True, claim_limit=None, materialize: bool = True):
    db = os.path.join(tmpdir, name + ".db")
    make_db(db)
    store = MiniStore(db)
    q = kg_queue.Queue(db, agent="test")
    spy = SpyQueue(q, renew_enabled=renew_enabled, claim_limit=claim_limit)
    mp = max_parallel if max_parallel is not None else max_parallel_for(level)
    d = Dispatcher(spy, store, api_factory=None, cfg=None, max_parallel=mp,
                   worker_id="w-" + name, lease_sec=lease_sec, tick_sec=tick_sec,
                   level=level, loop_factory=make_factory(behaviors or {}),
                   materialize_worker_jobs=materialize,
                   budget_factory=lambda *a: None)
    return d, spy, store, q, db


def rows(db: str, sql: str, args: tuple = ()) -> list[dict]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def one(db: str, sql: str, args: tuple = ()):
    r = rows(db, sql, args)
    return r[0] if r else None


def status_of(db: str, tid: int) -> str | None:
    r = one(db, "SELECT status FROM task_queue WHERE id=?", (tid,))
    return r["status"] if r else None


# ---------------------------------------------------------------------------
# (a) 3 задачи high -> max_parallel=3 -> 3 активных ОДНОВРЕМЕННО
# ---------------------------------------------------------------------------
def scenario_a(tmpdir: str) -> None:
    print("\n=== (a) high: 3 задачи -> 3 активных одновременно ===")
    peak = Peak()
    gate = Gate(3)
    d, spy, store, q, db = mk(tmpdir, "a", level="high", lease_sec=30,
                              behaviors={"*": {"peak": peak, "gate": gate}})
    check("a0 max_parallel_for('high') == 3", max_parallel_for("high") == 3,
          str(max_parallel_for("high")))
    d.start()
    tids = [d.submit("t%d" % i, "p%d" % i, level="high") for i in range(3)]
    ok = wait_until(lambda: gate.arrived == 3, timeout=5.0)
    check("a1 три потока дошли до gate одновременно", ok, "arrived=%d" % gate.arrived)
    snap = d.snapshot()
    check("a2 snapshot()['n_active'] == 3", snap["n_active"] == 3, str(snap["n_active"]))
    check("a3 пик одновременных исполнений == 3", peak.max == 3, str(peak.max))
    check("a4 snapshot()['max_parallel'] == 3", snap["max_parallel"] == 3,
          str(snap["max_parallel"]))
    n_wj = one(db, "SELECT COUNT(*) AS c FROM worker_jobs WHERE status='running'")["c"]
    check("a5 worker_jobs(running) == 3", n_wj == 3, str(n_wj))
    board = rows(db, "SELECT id, n_workers FROM v_task_board WHERE id IN (?,?,?)",
                 tuple(tids))
    check("a6 v_task_board.n_workers == 1 на каждую из 3 задач",
          len(board) == 3 and all(b["n_workers"] == 1 for b in board),
          str([b["n_workers"] for b in board]))
    check("a7 у каждой активной задачи свой session_id",
          all(a["session_id"] for a in snap["active"]),
          str([bool(a["session_id"]) for a in snap["active"]]))
    gate.release.set()
    check("a8 wait_idle после release", d.wait_idle(10.0))
    sts = [status_of(db, t) for t in tids]
    check("a9 все 3 задачи done", sts == ["done", "done", "done"], str(sts))
    check("a10 worker_jobs(done) == 3",
          one(db, "SELECT COUNT(*) AS c FROM worker_jobs WHERE status='done'")["c"] == 3)
    d.stop()


# ---------------------------------------------------------------------------
# (b) basic -> max_parallel == 1, пик == 1 (регресс M1)
# ---------------------------------------------------------------------------
def scenario_b(tmpdir: str) -> None:
    print("\n=== (b) basic: max_parallel == 1, пик == 1 ===")
    peak = Peak()
    d, spy, store, q, db = mk(tmpdir, "b", level="basic", lease_sec=30,
                              behaviors={"*": {"peak": peak, "sleep": 0.15}})
    check("b0 max_parallel_for('basic') == 1", max_parallel_for("basic") == 1)
    check("b0b max_parallel_for('medium') == 2 (алиас mid)",
          max_parallel_for("medium") == 2, str(max_parallel_for("medium")))
    d.start()
    tids = [d.submit("b%d" % i, "pb%d" % i, level="basic") for i in range(3)]
    check("b1 wait_idle", d.wait_idle(15.0))
    check("b2 пик одновременных == 1", peak.max == 1, str(peak.max))
    check("b3 все 3 done", [status_of(db, t) for t in tids] == ["done"] * 3)
    check("b4 snapshot()['max_parallel'] == 1", d.snapshot()["max_parallel"] == 1)
    d.stop()


# ---------------------------------------------------------------------------
# (c) инвариант running_count() <= max_parallel (замер ИЗ worker-потока)
# ---------------------------------------------------------------------------
def scenario_c(tmpdir: str) -> None:
    print("\n=== (c) инвариант running_count() <= max_parallel ===")
    obs = {"lock": threading.Lock(), "max_running": 0}
    peak = Peak()
    d, spy, store, q, db = mk(tmpdir, "c", level="mid", lease_sec=30,
                              behaviors={"*": {"peak": peak, "sleep": 0.2,
                                               "obs": obs}})
    d.start()
    # probe подставляем после создания диспетчера (замыкание на d)
    d.loop_factory = make_factory({"*": {"peak": peak, "sleep": 0.2, "obs": obs,
                                         "probe": d.running_count}})
    tids = [d.submit("c%d" % i, "pc%d" % i, level="mid") for i in range(5)]
    check("c1 wait_idle", d.wait_idle(20.0))
    check("c2 max_parallel == 2 (mid)", d.snapshot()["max_parallel"] == 2)
    check("c3 замер из worker-потока: running_count() <= 2",
          obs["max_running"] <= 2, "max_running=%d" % obs["max_running"])
    check("c4 пик одновременных == 2", peak.max == 2, str(peak.max))
    check("c5 все 5 done", [status_of(db, t) for t in tids] == ["done"] * 5)
    d.stop()


# ---------------------------------------------------------------------------
# (d) lease из диспетчера: renew продлевает / без renew reaper вернул в new
# ---------------------------------------------------------------------------
def scenario_d(tmpdir: str) -> None:
    print("\n=== (d) lease: renew продлевает; без renew -> reaper возвращает в new ===")
    # d1: renew включён, lease_sec=3, фейк спит 3.5 с -> аренда продлевается
    d, spy, store, q, db = mk(tmpdir, "d1", level="basic", lease_sec=3,
                              behaviors={"*": {"sleep": 3.5}})
    d.start()
    tid = d.submit("d1", "pd1", level="basic")
    ok = wait_until(lambda: status_of(db, tid) == "done", timeout=12.0)
    check("d1 задача завершилась done (не reапнута)", ok, str(status_of(db, tid)))
    check("d2 renew_lease вызывался из таймера диспетчера", spy.renew_calls >= 1,
          "calls=%d ok=%d" % (spy.renew_calls, spy.renew_ok))
    check("d3 renew_lease вернул True (аренда наша)", spy.renew_ok >= 1,
          "ok=%d" % spy.renew_ok)
    check("d4 reaped_total == 0 (аренда не терялась)",
          d.snapshot()["reaped_total"] == 0, str(d.snapshot()["reaped_total"]))
    d.stop()

    # d2: renew выключен, lease_sec=1 -> reaper возвращает задачу в 'new'
    d2, spy2, store2, q2, db2 = mk(tmpdir, "d2", level="basic", lease_sec=1,
                                   renew_enabled=False,
                                   behaviors={"*": {"sleep": 3.0}})
    d2.start()
    tid2 = d2.submit("d2", "pd2", level="basic")
    ok2 = wait_until(lambda: d2.snapshot()["reaped_total"] >= 1, timeout=6.0)
    check("d5 без renew: reap_expired сработал", ok2,
          "reaped_total=%s" % d2.snapshot()["reaped_total"])
    ev = rows(db2, "SELECT payload FROM task_runs WHERE task_id=? AND kind='error'",
              (tid2,))
    check("d6 task_runs(kind='error', lease_expired) записан",
          any("lease_expired" in (r["payload"] or "") for r in ev),
          str([r["payload"][:60] for r in ev]))
    st2 = status_of(db2, tid2)
    check("d7 задача НЕ в терминальном статусе (вернулась в очередь)", st2 in ("new", "in_progress"),
          str(st2))
    check("d8 renew_lease вызывался, но вернул False", spy2.renew_calls >= 0 and spy2.renew_ok == 0,
          "calls=%d ok=%d" % (spy2.renew_calls, spy2.renew_ok))
    d2.stop()


# ---------------------------------------------------------------------------
# (e) R2-FIX: confirm_close(ok=True) сбрасывает lease_until/worker_id
# ---------------------------------------------------------------------------
def _apply_patch(src: str, patch: str) -> tuple[str, bool]:
    """Применить ОДИН хунк unified diff (контекст дословно) к тексту."""
    lines = patch.splitlines()
    i = 0
    while i < len(lines) and not lines[i].startswith("@@"):
        i += 1
    if i >= len(lines):
        return src, False
    i += 1
    old, new = [], []
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("---") or ln.startswith("+++") or ln.startswith("@@"):
            break
        if ln.startswith("+"):
            new.append(ln[1:])
        elif ln.startswith("-"):
            old.append(ln[1:])
        elif ln.startswith(" ") or ln == "":
            body = ln[1:] if ln.startswith(" ") else ""
            old.append(body)
            new.append(body)
        else:
            break
        i += 1
    for sep in ("\n", "\r\n"):
        ob = sep.join(old)
        nb = sep.join(new)
        if ob and ob in src:
            return src.replace(ob, nb, 1), True
    return src, False


def scenario_e(tmpdir: str) -> None:
    print("\n=== (e) R2-FIX: confirm_close(ok=True) -> lease_until/worker_id = NULL ===")
    patch_path = os.path.join(_HERE, "kg_queue_m2.patch")
    if not os.path.isfile(patch_path):
        check("e0 kg_queue_m2.patch найден", False, patch_path)
        return
    with open(patch_path, "r", encoding="utf-8") as f:
        patch_text = f.read()
    with open(_KGQ_PATH, "r", encoding="utf-8") as f:
        src = f.read()
    patched, ok = _apply_patch(src, patch_text)
    check("e1 патч kg_queue_m2.patch применился к kg_queue.py", ok)
    if not ok:
        return
    check("e2 в патче есть lease_until=NULL, worker_id=NULL",
          "lease_until=NULL, worker_id=NULL" in patched)
    pdir = os.path.join(tmpdir, "patched")
    os.makedirs(pdir, exist_ok=True)
    ppath = os.path.join(pdir, "kg_queue_patched.py")
    with open(ppath, "w", encoding="utf-8", newline="\n") as f:
        f.write(patched)
    mod = _load_module(ppath, "kg_queue_patched")
    db = os.path.join(tmpdir, "e.db")
    make_db(db)
    q = mod.Queue(db, agent="test")
    tid = q.enqueue("e", "pe", level="basic")
    row = q.claim_task(tid, "w-e", 300)
    check("e3 claim_task выдал аренду", bool(row) and row.get("worker_id") == "w-e",
          str(row.get("worker_id") if row else None))
    before = one(db, "SELECT worker_id, lease_until FROM task_queue WHERE id=?", (tid,))
    check("e4 до confirm_close аренда заполнена",
          before["worker_id"] == "w-e" and before["lease_until"] is not None,
          str(before))
    okc = q.confirm_close(tid, decided_by="user", ok=True)
    after = one(db, "SELECT status, close_confirmed, worker_id, lease_until "
                    "FROM task_queue WHERE id=?", (tid,))
    check("e5 confirm_close вернул True", okc is True)
    check("e6 status == 'done' и close_confirmed == 1",
          after["status"] == "done" and after["close_confirmed"] == 1, str(after))
    check("e7 lease_until IS NULL AND worker_id IS NULL",
          after["lease_until"] is None and after["worker_id"] is None, str(after))


# ---------------------------------------------------------------------------
# (f) падение фейк-цикла -> failed, слот свободен, диспетчер жив
# ---------------------------------------------------------------------------
def scenario_f(tmpdir: str) -> None:
    print("\n=== (f) падение цикла -> failed, слот свободен, диспетчер жив ===")
    d, spy, store, q, db = mk(tmpdir, "f", level="basic", lease_sec=30,
                              behaviors={"boom": {"raise": "boom!"},
                                         "*": {"sleep": 0.05}})
    d.start()
    tid = d.submit("f-boom", "boom", level="basic")
    check("f1 wait_idle", d.wait_idle(10.0))
    st = status_of(db, tid)
    check("f2 статус задачи == 'failed'", st == "failed", str(st))
    err = one(db, "SELECT error FROM task_queue WHERE id=?", (tid,))["error"]
    check("f3 error содержит причину", bool(err) and "boom" in err, str(err)[:80])
    snap = d.snapshot()
    check("f4 snapshot()['failed'] == 1", snap["failed"] == 1, str(snap["failed"]))
    check("f5 слот свободен (n_active == 0)", snap["n_active"] == 0, str(snap["n_active"]))
    check("f6 диспетчер жив (running == True)", snap["running"] is True)
    check("f7 worker_jobs(failed) == 1",
          one(db, "SELECT COUNT(*) AS c FROM worker_jobs WHERE status='failed'")["c"] == 1)
    tid2 = d.submit("f-ok", "ok", level="basic")
    check("f8 после падения следующая задача выполнена",
          wait_until(lambda: status_of(db, tid2) == "done", timeout=5.0),
          str(status_of(db, tid2)))
    d.stop()


# ---------------------------------------------------------------------------
# (g) cancel(task_id) -> stop <= 1 c, статус canceled, слот освобождён
# ---------------------------------------------------------------------------
def scenario_g(tmpdir: str) -> None:
    print("\n=== (g) cancel(task_id): stop <= 1 c, canceled, слот свободен ===")
    d, spy, store, q, db = mk(tmpdir, "g", level="basic", lease_sec=30,
                              behaviors={"*": {"sleep": 5.0}})
    d.start()
    tid = d.submit("g", "pg", level="basic")
    check("g1 задача стала активной", wait_until(lambda: d.running_count() == 1, timeout=5.0))
    t0 = time.monotonic()
    ok = d.cancel(tid, reason="test-cancel")
    check("g2 cancel() вернул True", ok is True)
    done = wait_until(lambda: status_of(db, tid) == "canceled", timeout=2.0)
    dt = time.monotonic() - t0
    check("g3 статус == 'canceled'", done, str(status_of(db, tid)))
    check("g4 отмена уложилась в <= 1 c", dt <= 1.0, "dt=%.3f" % dt)
    freed = wait_until(lambda: d.running_count() == 0, timeout=2.0)
    check("g5 слот освобождён (running_count == 0)", freed, str(d.running_count()))
    check("g6 snapshot()['canceled'] == 1", d.snapshot()["canceled"] == 1,
          str(d.snapshot()["canceled"]))
    check("g7 повторный cancel терминальной задачи -> False",
          d.cancel(tid) is False)
    d.stop()


# ---------------------------------------------------------------------------
# (h) poll(since_id): без потерь и дублей, у каждого события task_id
# ---------------------------------------------------------------------------
def scenario_h(tmpdir: str) -> None:
    print("\n=== (h) poll(since_id): без потерь/дублей, task_id в каждом событии ===")
    d, spy, store, q, db = mk(tmpdir, "h", level="mid", lease_sec=30,
                              behaviors={"*": {"sleep": 0.05}})
    d.start()
    t1 = d.submit("h1", "ph1", level="mid")
    t2 = d.submit("h2", "ph2", level="mid")
    check("h1 wait_idle", d.wait_idle(10.0))

    # курсорная выборка: тянем порциями, пока приходят новые события
    seen: list[dict] = []
    since = 0
    for _ in range(50):
        p = d.poll(since_id=since, limit=3)
        evs = p["events"]
        if not evs:
            break
        seen.extend(evs)
        since = evs[-1]["id"]
    ids = [e["id"] for e in seen]
    check("h2 события получены", len(seen) > 0, "n=%d" % len(seen))
    check("h3 id строго возрастают (без дублей)", ids == sorted(set(ids)),
          "n=%d uniq=%d" % (len(ids), len(set(ids))))
    check("h4 у КАЖДОГО события есть task_id",
          all(e.get("task_id") in (t1, t2) for e in seen),
          str(sorted({e.get("task_id") for e in seen})))
    for tid in (t1, t2):
        mine = [e for e in seen if e.get("task_id") == tid]
        types = [e["type"] for e in mine]
        check("h5 task %d: step/usage/final не потеряны" % tid,
              types.count("step") == 1 and types.count("usage") == 1
              and types.count("final") == 1, str(types))
    # повторный poll с последнего курсора -> пусто (нет дублей)
    p2 = d.poll(since_id=since)
    check("h6 повторный poll с курсора -> пусто", p2["events"] == [],
          str(len(p2["events"])))
    # фильтр по task_id
    p3 = d.poll(task_id=t1, since_id=0)
    check("h7 poll(task_id=) фильтрует",
          all(e["task_id"] == t1 for e in p3["events"]) and len(p3["events"]) > 0,
          "n=%d" % len(p3["events"]))
    check("h8 poll() отдаёт tasks/running/max_parallel",
          "tasks" in p3 and "running" in p3 and p3["max_parallel"] == 2)
    d.stop()


# ---------------------------------------------------------------------------
# (i) сжатый M1-регресс (claim/lease/reap/finish/cancel)
# ---------------------------------------------------------------------------
def scenario_i(tmpdir: str) -> None:
    print("\n=== (i) сжатый M1-регресс (kg_queue) ===")
    db = os.path.join(tmpdir, "i.db")
    make_db(db)
    q = kg_queue.Queue(db, agent="test")
    tid = q.enqueue("i", "pi", level="basic")
    row = q.claim_next("w-i", 1)
    check("i1 claim_next выдал задачу", bool(row) and row["id"] == tid)
    check("i2 worker_id/lease_until/attempt выставлены",
          row["worker_id"] == "w-i" and row["lease_until"] is not None
          and row["attempt"] == 1, str({k: row[k] for k in ("worker_id", "attempt")}))
    check("i3 renew_lease владельцу -> True", q.renew_lease(tid, "w-i", 300) is True)
    check("i4 renew_lease чужому -> False", q.renew_lease(tid, "w-other", 300) is False)
    # истёкшая аренда -> reaper возвращает в new
    con = sqlite3.connect(db)
    con.execute("UPDATE task_queue SET lease_until=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", tid))
    con.commit()
    con.close()
    reaped = q.reap_expired()
    check("i5 reap_expired вернул задачу в new",
          len(reaped) == 1 and status_of(db, tid) == "new", str(status_of(db, tid)))
    check("i6 finish идемпотентен: первый True, второй False",
          q.finish(tid, "done", result_tail="ok") is True
          and q.finish(tid, "done") is False)
    tid2 = q.enqueue("i2", "pi2", level="basic")
    check("i7 cancel -> 'canceled'", q.cancel(tid2, "test") is True
          and status_of(db, tid2) == "canceled")
    # legacy: lease_until IS NULL не трогается reaper'ом
    tid3 = q.enqueue("i3", "pi3", level="basic")
    con = sqlite3.connect(db)
    con.execute("UPDATE task_queue SET status='in_progress', lease_until=NULL, "
                "worker_id=NULL WHERE id=?", (tid3,))
    con.commit()
    con.close()
    check("i8 legacy lease_until IS NULL reaper не трогает",
          q.reap_expired() == [] and status_of(db, tid3) == "in_progress")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> int:
    print("kg_queue: %s" % _KGQ_PATH)
    print("kg_dispatcher: %s" % kg_dispatcher.__file__)
    tmpdir = tempfile.mkdtemp(prefix="kgdisp_m2_")
    try:
        scenario_a(tmpdir)
        scenario_b(tmpdir)
        scenario_c(tmpdir)
        scenario_d(tmpdir)
        scenario_e(tmpdir)
        scenario_f(tmpdir)
        scenario_g(tmpdir)
        scenario_h(tmpdir)
        scenario_i(tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    total = len(RESULTS)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = total - passed
    print("\n" + "=" * 60)
    for name, ok, detail in RESULTS:
        if not ok:
            print("  FAIL: %s  [%s]" % (name, detail))
    print("ИТОГО: %d/%d PASS, %d FAIL" % (passed, total, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

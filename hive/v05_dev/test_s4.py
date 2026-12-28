# -*- coding: utf-8 -*-
"""test_s4.py — hive v0.5.0 (199251a8 S4, bravo c280).

Unit-тесты S4-модулей (stdlib unittest):
  A) s4_pricing — сид моделей, формула cost_rub (кэш по сниженной ставке);
  B) s4_usage_task_migration — apply_s4 идемпотентен, backfill, link_session;
  C) s4_budget — учёт шага, накопление, exceed -> waiting_human + task_runs
     kind='budget', degrade-safe (сбой БД не бросает).

Запуск:  python -m unittest test_s4 -v   (или: python test_s4.py)
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import s4_pricing          # noqa: E402
import s4_usage_task_migration as s4_mig  # noqa: E402
import s4_budget           # noqa: E402


def _mkdb(path: str, with_v2: bool = True) -> sqlite3.Connection:
    """Минимальная hive-БД: v1 usage + (опц.) v2 task_queue/task_runs.

    task_queue — по факту v05_dev/schema_v2.sql (колонка error есть в DDL)."""
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT, model TEXT, prompt_tokens INT, completion_tokens INT,
        total_tokens INT, cached_tokens INT, reasoning_tokens INT,
        latency_ms INT, ts TEXT);
    CREATE TABLE sessions (id TEXT PRIMARY KEY, task_id TEXT);
    """)
    if with_v2:
        con.executescript("""
        CREATE TABLE task_queue (id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT, status TEXT DEFAULT 'in_progress',
            cost_rub REAL DEFAULT 0, elapsed_sec INT DEFAULT 0,
            max_cost_rub REAL, max_minutes INT, error TEXT, updated_at TEXT);
        CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INT, session_id TEXT, kind TEXT, payload TEXT, ts TEXT);
        """)
    con.commit()
    return con


class TestPricing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = sqlite3.connect(os.path.join(self.tmp, "p.db"))
        s4_pricing.ensure_schema(self.con)

    def tearDown(self):
        self.con.close()
        for f in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, f))

    def test_seed_idempotent(self):
        r = s4_pricing.ensure_schema(self.con)
        self.assertTrue(r["ok"])
        self.assertEqual(r["seeded"], 0)  # повторный сид не добавляет

    def test_cost_formula_cached_discount(self):
        p = s4_pricing.price_for(self.con, "qwen3.8-27b")
        u = {"prompt_tokens": 1000, "completion_tokens": 100,
             "prompt_tokens_details": {"cached_tokens": 100}}
        c = s4_pricing.cost_rub_for_usage(u, p)
        exp = (900 * 45.0 + 100 * 4.5 + 100 * 180.0) / 1e6
        self.assertAlmostEqual(c, exp, places=12)

    def test_no_price_zero(self):
        self.assertEqual(s4_pricing.cost_rub_for_usage(
            {"prompt_tokens": 5}, None), 0.0)
        self.assertIsNone(s4_pricing.price_for(self.con, "no_such_model"))

    def test_cached_capped_by_prompt(self):
        p = s4_pricing.price_for(self.con, "qwen3.8-27b")
        # кэш > входа — физически невозможно; формула не даёт отрицательного
        u = {"prompt_tokens": 10, "completion_tokens": 0,
             "prompt_tokens_details": {"cached_tokens": 999}}
        c = s4_pricing.cost_rub_for_usage(u, p)
        self.assertGreaterEqual(c, 0.0)
        self.assertAlmostEqual(c, 10 * 4.5 / 1e6, places=12)


class TestMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "m.db")
        self.con = _mkdb(self.path)

    def tearDown(self):
        self.con.close()
        for f in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, f))

    def test_apply_idempotent(self):
        r1 = s4_mig.apply_s4(self.con)
        r2 = s4_mig.apply_s4(self.con)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["added"], ["usage.task_id", "usage.cost_rub"])
        self.assertEqual(r2["added"], [])  # повтор — ничего не добавляет
        cols = [r[1] for r in self.con.execute("PRAGMA table_info(usage)")]
        self.assertIn("task_id", cols)
        self.assertIn("cost_rub", cols)

    def test_backfill_from_sessions_and_session_task(self):
        s4_mig.apply_s4(self.con)
        self.con.execute("INSERT INTO sessions(id, task_id) VALUES('s1','7')")
        self.con.execute("INSERT INTO sessions(id) VALUES('s2')")
        self.con.execute(
            "INSERT INTO usage(session_id, model) VALUES('s1','m'),('s2','m')")
        s4_mig.link_session_to_task(self.con, "s2", 9)
        n = s4_mig.backfill_usage_task_ids(self.con)
        self.assertEqual(n, 2)
        got = dict(self.con.execute(
            "SELECT session_id, task_id FROM usage").fetchall())
        self.assertEqual(got, {"s1": "7", "s2": "9"})

    def test_link_idempotent(self):
        s4_mig.apply_s4(self.con)
        s4_mig.link_session_to_task(self.con, "sX", 1)
        s4_mig.link_session_to_task(self.con, "sX", 2)  # перезапись
        r = self.con.execute(
            "SELECT task_id FROM session_task WHERE session_id='sX'").fetchone()
        self.assertEqual(r[0], 2)


class FakeStore:
    """Минимум Store-интерфейса для S4Budget (execute + _lock + conn)."""

    def __init__(self, con):
        import threading
        self.conn = con
        self._lock = threading.RLock()

    def execute(self, sql, params=()):
        return self.conn.execute(sql, params)


class TestBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = _mkdb(os.path.join(self.tmp, "b.db"))
        s4_mig.apply_s4(self.con)      # usage.task_id / usage.cost_rub
        s4_pricing.ensure_schema(self.con)  # models_price + сид
        self.store = FakeStore(self.con)

    def tearDown(self):
        try:
            self.con.close()
        except sqlite3.Error:
            pass
        for f in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, f))

    def test_no_exceed_within_limit(self):
        self.con.execute(
            "INSERT INTO task_queue(title, max_cost_rub) VALUES('t', 100.0)")
        self.con.execute(
            "INSERT INTO usage(session_id, model, prompt_tokens,"
            " completion_tokens) VALUES('s1','qwen3.8-27b',100,10)")
        self.con.commit()
        b = s4_budget.S4Budget(self.store, 1, "s1")
        r = b.account_step("s1", 1,
                           {"prompt_tokens": 100, "completion_tokens": 10},
                           "qwen3.8-27b", 50)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["exceeded"])
        st = b.status_snapshot()
        self.assertEqual(st["status"], "in_progress")
        u = self.con.execute(
            "SELECT task_id, cost_rub FROM usage WHERE id=?",
            (r["usage_id"],)).fetchone()
        self.assertEqual(u[0], "1")
        self.assertGreater(u[1], 0.0)
        # накопление в task_queue:
        tq = self.con.execute(
            "SELECT cost_rub FROM task_queue WHERE id=1").fetchone()[0]
        self.assertGreater(tq, 0.0)

    def test_exceed_sets_waiting_human_and_budget_run(self):
        self.con.execute(
            "INSERT INTO task_queue(title, max_cost_rub) VALUES('t', 0.001)")
        self.con.execute(
            "INSERT INTO usage(session_id, model, prompt_tokens,"
            " completion_tokens) VALUES('s1','qwen3.8-27b',1000,100)")
        self.con.commit()
        b = s4_budget.S4Budget(self.store, 1, "s1")
        r = b.account_step("s1", 1,
                           {"prompt_tokens": 1000, "completion_tokens": 100},
                           "qwen3.8-27b", 50)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["exceeded"])
        self.assertIn("cost", r["reason"])
        st = b.status_snapshot()
        self.assertEqual(st["status"], "waiting_human")
        err = self.con.execute(
            "SELECT error FROM task_queue WHERE id=1").fetchone()[0]
        self.assertTrue(err and err.startswith("budget:"), err)
        runs = self.con.execute(
            "SELECT kind, payload FROM task_runs").fetchall()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0][0], "budget")
        self.assertIn("cost", runs[0][1])
        # повторный шаг после exceed НЕ дублирует budget-run (одна реакция)
        r2 = b.account_step("s1", 2,
                            {"prompt_tokens": 1000, "completion_tokens": 100},
                            "qwen3.8-27b", 50)
        self.assertTrue(r2["ok"], r2)
        n_runs = self.con.execute(
            "SELECT COUNT(*) FROM task_runs").fetchone()[0]
        self.assertEqual(n_runs, 1)

    def test_task_not_found_degrade(self):
        b = s4_budget.S4Budget(self.store, 999, "s1")
        r = b.account_step("s1", 1, {"prompt_tokens": 10}, "qwen3.8-27b", 1)
        self.assertEqual(r["reason"], "task_not_found")
        self.assertFalse(r["exceeded"])

    def test_db_error_degrades_not_raises(self):
        self.con.execute(
            "INSERT INTO task_queue(title) VALUES('t')")
        self.con.execute(
            "INSERT INTO usage(session_id, model, prompt_tokens,"
            " completion_tokens) VALUES('s1','m',10,1)")
        self.con.commit()
        b = s4_budget.S4Budget(self.store, 1, "s1")
        self.con.close()  # сбой БД посреди работы
        r = b.account_step("s1", 1, {"prompt_tokens": 10}, "m", 1)  # не бросает
        self.assertTrue(r["reason"].startswith("db_error")
                        or r["reason"].startswith("error"), r)
        self.assertFalse(r["ok"])

    def test_unknown_model_zero_cost_no_exceed(self):
        # Модель без цены: cost=0; лимит max_cost_rub=None => проверка
        # пропускается (как в kg_queue.budget_exceeded: None = лимит нет).
        self.con.execute("INSERT INTO task_queue(title) VALUES('t')")
        self.con.execute(
            "INSERT INTO usage(session_id, model, prompt_tokens,"
            " completion_tokens) VALUES('s1','unknown',1000,100)")
        self.con.commit()
        b = s4_budget.S4Budget(self.store, 1, "s1")
        r = b.account_step("s1", 1,
                           {"prompt_tokens": 1000, "completion_tokens": 100},
                           "unknown", 1)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["exceeded"])
        self.assertEqual(r["cost_rub"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

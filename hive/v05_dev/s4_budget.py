# -*- coding: utf-8 -*-
"""s4_budget.py — hive v0.5.0 (задача 199251a8, шаг S4, bravo c280).

П.3+П.4 GAP-карты (b2463f55, 199251a8_s4gap_final.md): проброс task_id в цикл
+ исполнение бюджета.

ФАКТЫ (по стейджу 84efa2e, подтверждено GAP-картой):
  * kg_queue.budget_exceeded(task_id) СУЩЕСТВУЕТ, но НИКЕМ не вызывается;
  * AgentLoop НЕ знает task_id (ни в __init__, ни в run, ни в cfg) => нужен
    проброс (PATCH_agent_loop.txt);
  * точка вставки — сразу после store.append_usage + _emit("usage") (548-550);
  * task_queue.status CHECK НЕ содержит 'paused_budget' => на превышение
    status='waiting_human' (допустимое значение) + task_runs(kind='budget')
    (разрешено schema_v2.sql:41) + UI-событие 'budget_stopped'.

Класс S4Budget:
  account_step(session_id, step, usage, model, latency_ms) -> dict:
      1) cost_rub шага (s4_pricing, цены из models_price);
      2) UPDATE usage SET task_id, cost_rub (строка шага = MAX(id) сессии);
      3) накопление task_queue.cost_rub += cost, elapsed_sec += dt;
      4) проверка лимитов max_cost_rub / max_minutes из task_queue;
      5) при превышении: task_runs(kind='budget'), status='waiting_human'.
  Деградация: любая ошибка НЕ роняет агент-цикл (return ok=False).
  stdlib-only. Соединение = то же, что у Store (check_same_thread=False).
"""
from __future__ import annotations

import sqlite3
import threading
import time

try:  # соседние модули S4 (тот же каталог)
    from . import s4_pricing
except ImportError:  # прямой запуск каталогом
    import s4_pricing


class S4Budget:
    """Бюджет-контроллер задачи (199251a8 S4).

    db — объект с публичным .execute(sql, params) -> cursor (Store подходит);
    commit — db.commit() или db.conn.commit (Store.commit может отсутствовать).
    task_id — из task_queue (колонка usage.task_id — TEXT). session_id — текущая.
    """

    def __init__(self, db, task_id, session_id: str):
        self.db = db
        self.task_id = task_id
        self.session_id = session_id
        self._lock = getattr(db, "_lock", None) or threading.RLock()
        self._t_last = time.monotonic()
        self.cost_total_rub = 0.0
        self.exceeded = None  # str — причина превышения (None = в норме)

    # ---------- внутреннее (ВСЕ обращения к БД под self._lock) ----------
    def _commit(self) -> None:
        try:
            self.db.commit()
        except AttributeError:
            self.db.conn.commit()

    def _ex(self, sql, params=()):
        with self._lock:
            return self.db.execute(sql, params)

    def _row(self, sql, params=()):
        with self._lock:
            cur = self.db.execute(sql, params)
            return cur.fetchone()

    # ---------- публичное ----------
    def account_step(self, session_id: str, step: int, usage: dict,
                     model: str, latency_ms: int) -> dict:
        """Учёт одного шага модели. НЕ бросает исключений (degrade-safe).

        Возврат: {ok, cost_rub, cost_total_rub, exceeded, reason, usage_id}
        """
        out = {"ok": False, "cost_rub": 0.0, "cost_total_rub": self.cost_total_rub,
               "exceeded": False, "reason": self.exceeded, "usage_id": None}
        try:
            with self._lock:
                cost = s4_pricing.cost_rub_for_usage(
                    usage or {}, s4_pricing.price_for(self.db, model))
                self.cost_total_rub = round(self.cost_total_rub + cost, 4)
                # (2) строка usage шага: MAX(id) текущей сессии (append_usage
                # вызван до нас тем же коннектом).
                row = self._row(
                    "SELECT MAX(id) AS m FROM usage WHERE session_id=?",
                    (session_id,))
                uid = row[0] if row is not None else None
                if uid is not None:
                    self._ex(
                        "UPDATE usage SET task_id=?, cost_rub=? WHERE id=?",
                        (str(self.task_id), cost, uid))
                    out["usage_id"] = uid
                # (3) накопление в task_queue (heartbeat-паттерн kg_queue).
                dt = max(0, int(time.monotonic() - self._t_last))
                self._t_last = time.monotonic()
                r = self._ex(
                    "UPDATE task_queue SET cost_rub=cost_rub+?, elapsed_sec=elapsed_sec+?,"
                    " updated_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now')"
                    " WHERE id=?", (cost, dt, self.task_id))
                if (r.rowcount or 0) == 0:
                    self._commit()
                    out["reason"] = "task_not_found"
                    return out  # задачи нет/удалена — деградация, цикл живёт
                # (4) проверка лимитов.
                reason = self._check_limits()
                if reason and self.exceeded is None:
                    self.exceeded = reason
                    self._on_exceeded(reason)
                    out["exceeded"] = True
                    out["reason"] = reason
                self._commit()
            out["ok"] = True
            out["cost_rub"] = cost
            out["cost_total_rub"] = self.cost_total_rub
            return out
        except sqlite3.Error as e:
            # БД-сбой не должен убивать агент-цикл: бюджет деградирует.
            out["reason"] = "db_error:" + type(e).__name__ + ":" + str(e)[:120]
            return out
        except Exception as e:  # noqa: BLE001 — деградация выше всего
            out["reason"] = "error:" + type(e).__name__ + ":" + str(e)[:120]
            return out

    # ---------- лимиты ----------
    def _check_limits(self) -> str | None:
        """Минимум-дубль kg_queue.budget_exceeded (своё чтение — модуль живёт
        без импорта v05_dev; логика сравнения 1-в-1). Вызов внутри self._lock."""
        row = self._row(
            "SELECT max_cost_rub, max_minutes, cost_rub, elapsed_sec"
            " FROM task_queue WHERE id=?", (self.task_id,))
        if row is None:
            return "task_not_found"
        max_cost, max_min, cur_cost, cur_sec = row
        if max_cost is not None and cur_cost >= max_cost:
            return "cost %.2f >= limit %.2f" % (cur_cost, max_cost)
        if max_min is not None and cur_sec >= max_min * 60:
            return "elapsed %ds >= limit %dmin" % (cur_sec, max_min)
        return None

    def _on_exceeded(self, reason: str) -> None:
        """(5) реакция: задача -> waiting_human (CHECK v2 значения
        'paused_budget' НЕТ — решение c279) + строка task_runs kind='budget'
        (разрешено DDL schema_v2.sql:41). Вызов внутри self._lock."""
        self._ex(
            "UPDATE task_queue SET status='waiting_human', error=?,"
            " updated_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now')"
            " WHERE id=? AND status IN ('in_progress','wait','new')",
            ("budget: " + reason[:400], self.task_id))
        payload = ('{"reason": "%s", "cost_rub": %s}'
                   % (reason[:300].replace('"', "'"), self.cost_total_rub))
        self._ex(
            "INSERT INTO task_runs(task_id, session_id, kind, payload)"
            " VALUES(?, ?, 'budget', ?)",
            (self.task_id, self.session_id, payload))

    def status_snapshot(self) -> dict:
        """Состояние для UI/отчёта (read-only)."""
        row = self._row(
            "SELECT cost_rub, max_cost_rub, elapsed_sec, max_minutes, status"
            " FROM task_queue WHERE id=?", (self.task_id,))
        if row is None:
            return {"ok": False, "reason": "task_not_found"}
        return {"ok": True, "cost_rub": row[0], "max_cost_rub": row[1],
                "elapsed_sec": row[2], "max_minutes": row[3], "status": row[4],
                "total_cost_rub": self.cost_total_rub, "exceeded": self.exceeded}


def make_from_store(store, task_id, session_id: str) -> S4Budget:
    """Фабрика: hive_agent.store.Store -> S4Budget (Store.execute публичный;
    commit через store.conn.commit)."""
    return S4Budget(store, task_id, session_id)


if __name__ == "__main__":
    # selftest: минимальная БД (usage v1 + task_queue/task_runs v2 + цены S4).
    import tempfile, os
    dbp = os.path.join(tempfile.mkdtemp(), "s4b.db")
    con = sqlite3.connect(dbp)
    con.executescript("""
    CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
        model TEXT, prompt_tokens INT, completion_tokens INT, total_tokens INT,
        cached_tokens INT, reasoning_tokens INT, latency_ms INT, ts TEXT);
    CREATE TABLE task_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT,
        status TEXT DEFAULT 'in_progress', cost_rub REAL DEFAULT 0,
        elapsed_sec INT DEFAULT 0, max_cost_rub REAL, max_minutes INT,
        updated_at TEXT);
    CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INT,
        session_id TEXT, kind TEXT, payload TEXT, ts TEXT);
    """)
    s4_pricing.ensure_schema(con)  # models_price + сид
    con.execute("INSERT INTO task_queue(title, max_cost_rub, max_minutes)"
                " VALUES('t1', 0.01, NULL)")
    con.execute("INSERT INTO usage(session_id, model, prompt_tokens,"
                " completion_tokens) VALUES('sess-test','qwen3.8-27b',1000,100)")
    con.commit()
    b = S4Budget(con, 1, "sess-test")
    r1 = b.account_step("sess-test", 1,
                        {"prompt_tokens": 1000, "completion_tokens": 100},
                        "qwen3.8-27b", 100)
    assert r1["ok"], r1
    assert r1["exceeded"] is True and "cost" in r1["reason"], r1  # 0.054 > 0.01
    st = b.status_snapshot()
    assert st["status"] == "waiting_human", st
    runs = con.execute("SELECT kind FROM task_runs").fetchall()
    assert runs == [("budget",)], runs
    u = con.execute("SELECT task_id, cost_rub FROM usage WHERE id=?",
                    (r1["usage_id"],)).fetchone()
    assert u[0] == "1" and abs(u[1] - 0.054) < 1e-9, u
    con.close()
    os.unlink(dbp)
    print("s4_budget selftest OK:", r1["reason"], "total=", st["cost_rub"])

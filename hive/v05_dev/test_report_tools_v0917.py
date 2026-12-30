# -*- coding: utf-8 -*-
"""test_report_tools_v0917.py — 0.9.17 P9(a): report_to_human -> human_request.

Проверяет:
  T1 kind-маппинг: 'report' -> kind='info' (CHECK-совместимо), 'question' -> 'question';
     status='wait' (значения 'replied' в схеме НЕТ — RISK-1);
  T2 INSERT валиден по CHECK-ограничениям human_request (schema_v2.sql:64-75);
  T3 kind='report' НЕ ждёт (answered не возвращается, request_id есть);
  T4 kind='question' + ответ человека (другой поток пишет human_response) ->
     answered=True, answer в ответе инструмента;
  T5 kind='question' + таймаут (5 c) -> answered=False, reason='timeout',
     строка ОСТАЁТСЯ в human_request (status='wait');
  T6 stop-событие разблокирует ожидание (reason='stopped');
  T7 валидация: пустой text / неизвестный kind -> ok=False;
  T8 task_id пишется в human_request.task_id (INTEGER), мусор -> NULL.

Запуск: python v05_dev/test_report_tools_v0917.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from hive_agent.tools import report_tools as rt          # noqa: E402

FAILS = []

# DDL — дословно из v05_dev/schema_v2.sql:64-75 (CHECK-ограничения обязательны)
DDL = """
CREATE TABLE IF NOT EXISTS human_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    session_id TEXT,
    status TEXT NOT NULL DEFAULT 'wait' CHECK (status IN ('wait','new','answered','done','canceled')),
    quest TEXT NOT NULL,
    human_response TEXT,
    kind TEXT NOT NULL DEFAULT 'question' CHECK (kind IN ('question','confirm_close','permission','info')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    answered_at TEXT,
    delivered_at TEXT
);
"""


def check(name, cond, extra=""):
    if cond:
        print("PASS %s %s" % (name, extra))
    else:
        print("FAIL %s %s" % (name, extra))
        FAILS.append(name)


class _Store:
    """Мини-Store: те же методы execute/query_all, что у hive_agent.store.Store."""

    def __init__(self, db_path):
        self.db_path = db_path

    def execute(self, sql, params=()):
        con = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            con.execute(sql, params)
            con.commit()
        finally:
            con.close()

    def query_all(self, sql, params=()):
        con = sqlite3.connect(self.db_path, timeout=10.0)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            con.close()


def _rows(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def main():
    tmp = tempfile.mkdtemp(prefix="hive_p9_")
    db_path = os.path.join(tmp, "queue.db")
    con = sqlite3.connect(db_path)
    con.executescript(DDL)
    con.commit()
    con.close()
    store = _Store(db_path)
    ctx = {"store": store, "session_id": "sess-1", "task_id": 42}

    # ---------------- T1/T2/T3: report ----------------
    r = json.loads(rt.report_to_human(ctx, {"text": "Итог: сделано то-то", "kind": "report"}))
    check("T1.report_ok", r.get("ok") is True, str(r.get("error") or ""))
    check("T1.kind_map_report", r.get("kind_db") == "info", "kind_db=%r" % r.get("kind_db"))
    check("T1.kind_public_kept", r.get("kind") == "report")
    check("T3.no_wait_for_report", "answered" not in r)
    rid = r.get("request_id")
    check("T3.request_id", isinstance(rid, int) and rid > 0, "id=%r" % rid)
    row = _rows(db_path, "SELECT * FROM human_request WHERE id=?", (rid,))[0]
    check("T2.insert_valid_check", row["kind"] == "info" and row["status"] == "wait",
          "kind=%s status=%s" % (row["kind"], row["status"]))
    check("T8.task_id_written", row["task_id"] == 42, "task_id=%r" % row["task_id"])
    check("T2.quest_text", row["quest"].startswith("Итог:"))

    # ---------------- T4: question + ответ человека ----------------
    def _answer_later(req_id_holder):
        time.sleep(1.0)
        rows = _rows(db_path, "SELECT id FROM human_request WHERE kind='question'"
                              " ORDER BY id DESC LIMIT 1")
        if rows:
            con2 = sqlite3.connect(db_path)
            con2.execute("UPDATE human_request SET human_response=?, status='answered',"
                         " answered_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now')"
                         " WHERE id=?", ("да, продолжай", rows[0]["id"]))
            con2.commit()
            con2.close()

    th = threading.Thread(target=_answer_later, args=(None,), daemon=True)
    th.start()
    r2 = json.loads(rt.report_to_human(
        ctx, {"text": "Продолжать ли выкладку?", "kind": "question", "timeout_sec": 10}))
    th.join(timeout=2)
    check("T4.question_ok", r2.get("ok") is True, str(r2.get("error") or ""))
    check("T4.kind_map_question", r2.get("kind_db") == "question")
    check("T4.answered", r2.get("answered") is True, "answered=%r" % r2.get("answered"))
    check("T4.answer_text", r2.get("answer") == "да, продолжай",
          "answer=%r" % r2.get("answer"))
    check("T4.status_answered", r2.get("status") == "answered", str(r2.get("status")))

    # ---------------- T5: таймаут (5 c, минимум клампа) ----------------
    t0 = time.monotonic()
    r3 = json.loads(rt.report_to_human(
        ctx, {"text": "Вопрос без ответа", "kind": "question", "timeout_sec": 5}))
    dt = time.monotonic() - t0
    check("T5.timeout_ok", r3.get("ok") is True, str(r3.get("error") or ""))
    check("T5.not_answered", r3.get("answered") is False)
    check("T5.reason_timeout", r3.get("reason") == "timeout", str(r3.get("reason")))
    check("T5.waited_about_5s", 4.0 <= dt <= 9.0, "dt=%.2fs" % dt)
    row3 = _rows(db_path, "SELECT status, kind FROM human_request WHERE id=?",
                 (r3.get("request_id"),))[0]
    check("T5.row_stays_wait", row3["status"] == "wait" and row3["kind"] == "question",
          "status=%s kind=%s" % (row3["status"], row3["kind"]))

    # ---------------- T6: stop-событие разблокирует ----------------
    stop = threading.Event()

    def _set_stop():
        time.sleep(1.0)
        stop.set()

    threading.Thread(target=_set_stop, daemon=True).start()
    t0 = time.monotonic()
    r4 = json.loads(rt.report_to_human(
        {"store": store, "session_id": "sess-1", "task_id": 42, "stop": stop},
        {"text": "Вопрос, который прервут", "kind": "question", "timeout_sec": 60}))
    dt4 = time.monotonic() - t0
    check("T6.stopped", r4.get("ok") is False and r4.get("reason") == "stopped",
          "reason=%r" % r4.get("reason"))
    check("T6.unblocked_fast", dt4 < 5.0, "dt=%.2fs" % dt4)

    # ---------------- T7: валидация ----------------
    r5 = json.loads(rt.report_to_human(ctx, {"text": "   "}))
    check("T7.empty_text_rejected", r5.get("ok") is False)
    r6 = json.loads(rt.report_to_human(ctx, {"text": "x", "kind": "replied"}))
    check("T7.bad_kind_rejected", r6.get("ok") is False)
    r7 = json.loads(rt.report_to_human(ctx, {"text": "x", "kind": "info"}))
    check("T7.info_alias_ok", r7.get("ok") is True and r7.get("kind_db") == "info")

    # ---------------- T8: мусорный task_id -> NULL ----------------
    r8 = json.loads(rt.report_to_human(
        {"store": store, "session_id": "s", "task_id": "не-число"},
        {"text": "отчёт без task_id", "kind": "report"}))
    row8 = _rows(db_path, "SELECT task_id FROM human_request WHERE id=?",
                 (r8.get("request_id"),))[0]
    check("T8.bad_task_id_null", row8["task_id"] is None, "task_id=%r" % row8["task_id"])

    # ---------------- T9: fallback без ctx["store"] (прямой sqlite3) ----------------
    class _Cfg:
        # rest#20 senior-fix: класс на уровне функции не видит локальную db_path
        # (было NameError; смысл T9 сохранён — fallback без ctx["store"])
        def __init__(self, dp):
            self.db_path = dp

    r9 = json.loads(rt.report_to_human({"cfg": _Cfg(db_path), "session_id": "s2"},
                                       {"text": "отчёт через fallback", "kind": "report"}))
    check("T9.fallback_db", r9.get("ok") is True, str(r9.get("error") or ""))

    print("---")
    if FAILS:
        print("RESULT: FAIL (%d): %s" % (len(FAILS), ", ".join(FAILS)))
        sys.exit(1)
    print("RESULT: PASS (все проверки P9(a) пройдены)")


if __name__ == "__main__":
    main()

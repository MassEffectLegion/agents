# -*- coding: utf-8 -*-
"""test_tokens_p3_v0917.py — тест 0.9.17 P3 (токены + agent в messages/tool_events).

Проверяет (ТЗ P3):
  1) колонки prompt_tokens/completion_tokens/total_tokens/agent создаются
     в messages И в tool_events (Store.__init__ -> _bootstrap_p3);
  2) миграция ИДЕМПОТЕНТНА: повторный _bootstrap_p3 -> applied=[] / skipped=True;
  3) запись usage попадает в строки: append_message(..., prompt_tokens=...) и
     append_tool_event(..., total_tokens=..., agent=...) читаются обратно;
  4) обратная совместимость: старые вызовы БЕЗ новых аргументов не ломаются;
  5) таблица usage НЕ изменена (прямой запрет ТЗ).

Запуск:  python v05_dev\\test_tokens_p3_v0917.py
"""
from __future__ import annotations

import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print("PASS %s" % name)
    else:
        print("FAIL %s %s" % (name, detail))
        FAILED.append(name)


def _cols(con, table):
    return {r[1] for r in con.execute("PRAGMA table_info(%s)" % table).fetchall()}


def main():
    from hive_agent.store import Store, _bootstrap_p3

    tmp = tempfile.mkdtemp(prefix="p3_tokens_")
    db = os.path.join(tmp, "hive.db")
    st = Store(db)
    try:
        # 1) колонки созданы
        mc = _cols(st.conn, "messages")
        tc = _cols(st.conn, "tool_events")
        need = {"prompt_tokens", "completion_tokens", "total_tokens", "agent"}
        check("messages: +4 колонки P3", need <= mc, "нет: %s" % sorted(need - mc))
        check("tool_events: +4 колонки P3", need <= tc, "нет: %s" % sorted(need - tc))

        # 5) usage НЕ изменена
        uc = _cols(st.conn, "usage")
        check("usage: колонки НЕ менялись",
              uc == {"id", "session_id", "model", "prompt_tokens",
                     "completion_tokens", "total_tokens", "cached_tokens",
                     "reasoning_tokens", "latency_ms", "ts"},
              "usage=%s" % sorted(uc))

        # 2) идемпотентность
        r2 = _bootstrap_p3(st.conn, st._lock, db)
        check("повторный _bootstrap_p3 = no-op",
              r2.get("applied") == [] and r2.get("skipped") is True, str(r2))

        # 3) запись usage в строки
        sid = st.create_session("test-model", task="p3")
        mid = st.append_message(sid, "assistant", "ответ", model="test-model",
                                finish_reason="stop", step=1,
                                prompt_tokens=11, completion_tokens=22,
                                total_tokens=33, agent="bravo")
        row = st.query_all("SELECT prompt_tokens, completion_tokens, total_tokens, "
                           "agent FROM messages WHERE id=?", (mid,))[0]
        check("messages: usage+agent записаны",
              (row["prompt_tokens"], row["completion_tokens"],
               row["total_tokens"], row["agent"]) == (11, 22, 33, "bravo"),
              str(row))

        eid = st.append_tool_event(sid, "tc-1", "file_read", {"path": "x"},
                                   ok=True, result="{}", latency_ms=5,
                                   confirmed_by_user=None, message_id=mid,
                                   prompt_tokens=11, completion_tokens=22,
                                   total_tokens=33, agent="bravo")
        erow = st.query_all("SELECT prompt_tokens, completion_tokens, total_tokens, "
                            "agent FROM tool_events WHERE id=?", (eid,))[0]
        check("tool_events: usage+agent записаны",
              (erow["prompt_tokens"], erow["completion_tokens"],
               erow["total_tokens"], erow["agent"]) == (11, 22, 33, "bravo"),
              str(erow))

        # 4) обратная совместимость (старые вызовы без новых аргументов)
        mid2 = st.append_message(sid, "user", "вопрос", step=0)
        row2 = st.query_all("SELECT prompt_tokens, agent FROM messages WHERE id=?",
                            (mid2,))[0]
        check("append_message без новых аргументов работает",
              row2["prompt_tokens"] is None and row2["agent"] is None, str(row2))
        eid2 = st.append_tool_event(sid, "tc-2", "grep", {})
        erow2 = st.query_all("SELECT total_tokens, agent FROM tool_events WHERE id=?",
                             (eid2,))[0]
        check("append_tool_event без новых аргументов работает",
              erow2["total_tokens"] is None and erow2["agent"] is None, str(erow2))
    finally:
        try:
            st.close()
        except Exception:  # noqa: BLE001
            pass

    print("---")
    if FAILED:
        print("FAILED: %d (%s)" % (len(FAILED), ", ".join(FAILED)))
        return 1
    print("ALL PASS (P3 tokens)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

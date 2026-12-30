# -*- coding: utf-8 -*-
"""apply_c3_p3_v0917.py — 0.9.17 P3: токены + имя агента в messages и tool_events.

ТЗ 0.9.17 P3 (ЦИКЛ-4, key_dsf4):
  * hive_agent/schema.sql — +4 колонки в messages И +4 в tool_events:
    prompt_tokens INT, completion_tokens INT, total_tokens INT, agent TEXT.
    Таблица usage НЕ меняется (прямой запрет ТЗ).
  * hive_agent/store.py — идемпотентная миграция _bootstrap_p3 (паттерн
    _bootstrap_p4 / _add_columns), вызов из Store.__init__ рядом с _bootstrap_p4;
    append_tool_event/append_message принимают новые kwargs ТОЛЬКО с дефолтами
    (обратная совместимость: старые вызовы не ломаются).
  * hive_agent/agent_loop.py — после LLM-вызова usage (prompt/completion/total)
    пишется в assistant-строку messages и в tool_events (токены того вызова,
    который породил инструмент) + имя агента (self.role_name / cfg.role).

Семантика (эталон v05_dev/apply_crlf_batch_v0917.py):
  bytes -> детект EOL (CRLF/LF) -> LF-норм -> fail-closed: ВСЕ якоря РОВНО 1
  (count != 1 -> sys.exit(2), файл НЕ тронут) -> replace -> возврат EOL ->
  .tmp -> os.replace. Печать: OK <file> <n> hunk(s) applied (EOL=...).
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# ============================== schema.sql ================================ #
SCHEMA_MSG_ANCHOR = (
    "    model TEXT,\n"
    "    finish_reason TEXT,\n"
    "    created_at TEXT NOT NULL\n"
    ");\n"
)
SCHEMA_MSG_REPL = (
    "    model TEXT,\n"
    "    finish_reason TEXT,\n"
    "    created_at TEXT NOT NULL,\n"
    "    -- 0.9.17 P3: токены LLM-вызова и имя агента (таблица usage НЕ меняется)\n"
    "    prompt_tokens INTEGER,\n"
    "    completion_tokens INTEGER,\n"
    "    total_tokens INTEGER,\n"
    "    agent TEXT\n"
    ");\n"
)
SCHEMA_TOOL_ANCHOR = (
    "    latency_ms INTEGER,\n"
    "    confirmed_by_user INTEGER,\n"
    "    ts TEXT NOT NULL\n"
    ");\n"
)
SCHEMA_TOOL_REPL = (
    "    latency_ms INTEGER,\n"
    "    confirmed_by_user INTEGER,\n"
    "    ts TEXT NOT NULL,\n"
    "    -- 0.9.17 P3: токены LLM-вызова, породившего инструмент, и имя агента\n"
    "    prompt_tokens INTEGER,\n"
    "    completion_tokens INTEGER,\n"
    "    total_tokens INTEGER,\n"
    "    agent TEXT\n"
    ");\n"
)

# =============================== store.py ================================= #
STORE_FUNC_ANCHOR = (
    "# ---------- 0.9.15.1 (P0-3): agent_audit — append-only аудит control-plane ----------\n"
)
STORE_FUNC_NEW = (
    "# ---------- 0.9.17 P3: токены + имя агента в messages/tool_events ----------\n"
    "# ТЗ 0.9.17 P3: таблица usage НЕ меняется (прямой запрет). Токены LLM-вызова\n"
    "# пишутся в САМУ строку messages (assistant) и в tool_events (токены того\n"
    "# вызова, который породил инструмент) + имя агента. Миграция аддитивная и\n"
    "# идемпотентная (паттерн _bootstrap_p4 / _add_columns).\n"
    "_P3_MSG_COLS = ((\"prompt_tokens\", \"INTEGER\"),\n"
    "                (\"completion_tokens\", \"INTEGER\"),\n"
    "                (\"total_tokens\", \"INTEGER\"),\n"
    "                (\"agent\", \"TEXT\"))\n"
    "_P3_TOOL_COLS = ((\"prompt_tokens\", \"INTEGER\"),\n"
    "                 (\"completion_tokens\", \"INTEGER\"),\n"
    "                 (\"total_tokens\", \"INTEGER\"),\n"
    "                 (\"agent\", \"TEXT\"))\n"
    "\n"
    "\n"
    "def _bootstrap_p3(con: sqlite3.Connection, lock, db_path: str) -> dict:\n"
    "    \"\"\"0.9.17 P3: +4 колонки в messages и +4 в tool_events (идемпотентно).\n"
    "\n"
    "    Повторный прогон = no-op (schema_meta-флаг schema_p3_version='1').\n"
    "    \"\"\"\n"
    "    info = {\"applied\": [], \"skipped\": False, \"error\": \"\"}\n"
    "    try:\n"
    "        with lock:\n"
    "            if _table_exists(con, \"messages\"):\n"
    "                info[\"applied\"] += [\"messages.\" + c for c in\n"
    "                                    _add_columns(con, \"messages\", _P3_MSG_COLS)]\n"
    "            if _table_exists(con, \"tool_events\"):\n"
    "                info[\"applied\"] += [\"tool_events.\" + c for c in\n"
    "                                    _add_columns(con, \"tool_events\", _P3_TOOL_COLS)]\n"
    "            if not info[\"applied\"]:\n"
    "                info[\"skipped\"] = True\n"
    "            else:\n"
    "                con.execute(\n"
    "                    \"INSERT INTO schema_meta(key,value) VALUES('schema_p3_version','1') \"\n"
    "                    \"ON CONFLICT(key) DO UPDATE SET value=excluded.value\")\n"
    "            con.commit()\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        info[\"error\"] = \"%s: %s\" % (type(e).__name__, e)\n"
    "        try:\n"
    "            con.rollback()\n"
    "        except Exception:  # noqa: BLE001\n"
    "            pass\n"
    "    return info\n"
    "\n"
    "\n"
)
STORE_FUNC_REPL = STORE_FUNC_NEW + STORE_FUNC_ANCHOR

STORE_CALL_ANCHOR = (
    "        self.schema_bootstrap_p4 = _bootstrap_p4(self.conn, self._lock, self.db_path)\n"
)
STORE_CALL_REPL = (
    "        self.schema_bootstrap_p4 = _bootstrap_p4(self.conn, self._lock, self.db_path)\n"
    "        # 0.9.17 P3: токены+agent в messages/tool_events (идемпотентно, no-op на hive.db).\n"
    "        self.schema_bootstrap_p3 = _bootstrap_p3(self.conn, self._lock, self.db_path)\n"
)

STORE_TOOL_ANCHOR = (
    "    def append_tool_event(self, session_id, tool_call_id, name, args,\n"
    "                          ok=None, result=None, latency_ms=None,\n"
    "                          confirmed_by_user=None, message_id=None) -> int:\n"
    "        a = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)\n"
    "        if result is not None and not isinstance(result, str):\n"
    "            result = json.dumps(result, ensure_ascii=False, default=str)\n"
    "        if result is not None and len(result) > 20000:\n"
    "            result = result[:20000] + \"…[truncated]\"\n"
    "        cur = self.execute(\n"
    "            \"INSERT INTO tool_events (session_id, message_id, tool_call_id, name, args, \"\n"
    "            \"ok, result, latency_ms, confirmed_by_user, ts) \"\n"
    "            \"VALUES (?,?,?,?,?,?,?,?,?,?)\",\n"
    "            (session_id, message_id, tool_call_id, name, a,\n"
    "             ok, result, latency_ms, confirmed_by_user, now_iso()),\n"
    "        )\n"
    "        return cur.lastrowid\n"
)
STORE_TOOL_REPL = (
    "    def append_tool_event(self, session_id, tool_call_id, name, args,\n"
    "                          ok=None, result=None, latency_ms=None,\n"
    "                          confirmed_by_user=None, message_id=None,\n"
    "                          prompt_tokens=None, completion_tokens=None,\n"
    "                          total_tokens=None, agent=None) -> int:\n"
    "        # 0.9.17 P3: новые аргументы ТОЛЬКО с дефолтами — старые вызовы\n"
    "        # (10 позиционных) работают как раньше (обратная совместимость).\n"
    "        a = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)\n"
    "        if result is not None and not isinstance(result, str):\n"
    "            result = json.dumps(result, ensure_ascii=False, default=str)\n"
    "        if result is not None and len(result) > 20000:\n"
    "            result = result[:20000] + \"…[truncated]\"\n"
    "        _vals = (session_id, message_id, tool_call_id, name, a,\n"
    "                 ok, result, latency_ms, confirmed_by_user, now_iso(),\n"
    "                 prompt_tokens, completion_tokens, total_tokens, agent)\n"
    "        try:\n"
    "            cur = self.execute(\n"
    "                \"INSERT INTO tool_events (session_id, message_id, tool_call_id, name, \"\n"
    "                \"args, ok, result, latency_ms, confirmed_by_user, ts, prompt_tokens, \"\n"
    "                \"completion_tokens, total_tokens, agent) \"\n"
    "                \"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)\", _vals)\n"
    "        except sqlite3.OperationalError:\n"
    "            # 0.9.17 P3: старая БД без колонок (миграция не прошла) — прежний INSERT.\n"
    "            cur = self.execute(\n"
    "                \"INSERT INTO tool_events (session_id, message_id, tool_call_id, name, \"\n"
    "                \"args, ok, result, latency_ms, confirmed_by_user, ts) \"\n"
    "                \"VALUES (?,?,?,?,?,?,?,?,?,?)\", _vals[:10])\n"
    "        return cur.lastrowid\n"
)

STORE_MSG_ANCHOR = (
    "    def append_message(self, session_id, role, content=None, reasoning=None,\n"
    "                       tool_calls=None, tool_call_id=None, name=None,\n"
    "                       model=None, finish_reason=None, step=0) -> int:\n"
    "        tc = tool_calls if isinstance(tool_calls, str) else json.dumps(tool_calls or [], ensure_ascii=False)\n"
    "        cur = self.execute(\n"
    "            \"INSERT INTO messages (session_id, step, role, content, reasoning, tool_calls, \"\n"
    "            \"tool_call_id, name, model, finish_reason, created_at) \"\n"
    "            \"VALUES (?,?,?,?,?,?,?,?,?,?,?)\",\n"
    "            (session_id, int(step), role, content, reasoning, tc,\n"
    "             tool_call_id, name, model, finish_reason, now_iso()),\n"
    "        )\n"
    "        return cur.lastrowid\n"
)
STORE_MSG_REPL = (
    "    def append_message(self, session_id, role, content=None, reasoning=None,\n"
    "                       tool_calls=None, tool_call_id=None, name=None,\n"
    "                       model=None, finish_reason=None, step=0,\n"
    "                       prompt_tokens=None, completion_tokens=None,\n"
    "                       total_tokens=None, agent=None) -> int:\n"
    "        # 0.9.17 P3: токены LLM-вызова + имя агента (kwargs с дефолтами —\n"
    "        # старые вызовы не ломаются).\n"
    "        tc = tool_calls if isinstance(tool_calls, str) else json.dumps(tool_calls or [], ensure_ascii=False)\n"
    "        _vals = (session_id, int(step), role, content, reasoning, tc,\n"
    "                 tool_call_id, name, model, finish_reason, now_iso(),\n"
    "                 prompt_tokens, completion_tokens, total_tokens, agent)\n"
    "        try:\n"
    "            cur = self.execute(\n"
    "                \"INSERT INTO messages (session_id, step, role, content, reasoning, \"\n"
    "                \"tool_calls, tool_call_id, name, model, finish_reason, created_at, \"\n"
    "                \"prompt_tokens, completion_tokens, total_tokens, agent) \"\n"
    "                \"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)\", _vals)\n"
    "        except sqlite3.OperationalError:\n"
    "            # 0.9.17 P3: старая БД без колонок — прежний INSERT (11 полей).\n"
    "            cur = self.execute(\n"
    "                \"INSERT INTO messages (session_id, step, role, content, reasoning, \"\n"
    "                \"tool_calls, tool_call_id, name, model, finish_reason, created_at) \"\n"
    "                \"VALUES (?,?,?,?,?,?,?,?,?,?,?)\", _vals[:11])\n"
    "        return cur.lastrowid\n"
)

# ============================= agent_loop.py ============================== #
LOOP_AGENT_ANCHOR = (
    "    # ---------- события ----------\n"
    "    def _emit(self, etype: str, **payload) -> None:\n"
)
LOOP_AGENT_REPL = (
    "    # ---------- 0.9.17 P3: имя агента для колонок agent ----------\n"
    "    def _agent_name(self) -> str:\n"
    "        \"\"\"Имя агента для messages.agent / tool_events.agent.\n"
    "\n"
    "        Источник — РЕАЛЬНЫЙ контекст цикла: role_name (диспетчер, 0.9.14 п.5),\n"
    "        иначе cfg.role (agent|worker|coordinator|reviewer), иначе 'agent'.\n"
    "        \"\"\"\n"
    "        rn = str(getattr(self, \"role_name\", \"\") or \"\").strip()\n"
    "        if rn:\n"
    "            return rn\n"
    "        rl = str(getattr(self.cfg, \"role\", \"\") or \"\").strip()\n"
    "        return rl or \"agent\"\n"
    "\n"
    "    # ---------- события ----------\n"
    "    def _emit(self, etype: str, **payload) -> None:\n"
)

LOOP_USAGE_ANCHOR = (
    "            u = resp.get(\"usage\") or {}\n"
    "            self.usage_total.add(u, resp[\"_latency_ms\"])\n"
    "            self.store.append_usage(session_id, step, self.cfg.model, u,\n"
    "                                    resp[\"_latency_ms\"])\n"
    "            self._emit(\"usage\", **self.usage_total.as_dict())\n"
)
LOOP_USAGE_REPL = (
    "            u = resp.get(\"usage\") or {}\n"
    "            self.usage_total.add(u, resp[\"_latency_ms\"])\n"
    "            self.store.append_usage(session_id, step, self.cfg.model, u,\n"
    "                                    resp[\"_latency_ms\"])\n"
    "            self._emit(\"usage\", **self.usage_total.as_dict())\n"
    "            # 0.9.17 P3: токены ЭТОГО LLM-вызова + имя агента — в assistant-строку\n"
    "            # messages и в tool_events (таблица usage НЕ меняется). Значения кладём\n"
    "            # в self, чтобы _handle_tool_call записал их в tool_events этого шага.\n"
    "            _p3_prompt = int(u.get(\"prompt_tokens\", 0) or 0)\n"
    "            _p3_completion = int(u.get(\"completion_tokens\", 0) or 0)\n"
    "            _p3_total = int(u.get(\"total_tokens\", 0) or 0)\n"
    "            self._p3_usage = {\"prompt_tokens\": _p3_prompt,\n"
    "                              \"completion_tokens\": _p3_completion,\n"
    "                              \"total_tokens\": _p3_total}\n"
    "            self._p3_agent = self._agent_name()\n"
)

LOOP_MSG_ANCHOR = (
    "            self.store.append_message(session_id, \"assistant\", msg.get(\"content\"),\n"
    "                                      reasoning=msg.get(\"reasoning_content\"),\n"
    "                                      tool_calls=msg.get(\"tool_calls\"),\n"
    "                                      model=self.cfg.model, finish_reason=finish,\n"
    "                                      step=step)\n"
)
LOOP_MSG_REPL = (
    "            self.store.append_message(session_id, \"assistant\", msg.get(\"content\"),\n"
    "                                      reasoning=msg.get(\"reasoning_content\"),\n"
    "                                      tool_calls=msg.get(\"tool_calls\"),\n"
    "                                      model=self.cfg.model, finish_reason=finish,\n"
    "                                      step=step,\n"
    "                                      # 0.9.17 P3: токены этого LLM-вызова + агент\n"
    "                                      prompt_tokens=_p3_prompt,\n"
    "                                      completion_tokens=_p3_completion,\n"
    "                                      total_tokens=_p3_total,\n"
    "                                      agent=self._p3_agent)\n"
)

LOOP_TOOL_ANCHOR = (
    "        self._emit(\"tool_call_start\", tool_call_id=tc_id, name=name, args=args)\n"
    "        event_id = self.store.append_tool_event(session_id, tc_id, name, args)\n"
)
LOOP_TOOL_REPL = (
    "        self._emit(\"tool_call_start\", tool_call_id=tc_id, name=name, args=args)\n"
    "        # 0.9.17 P3: токены LLM-вызова, породившего этот инструмент, + имя агента\n"
    "        _p3u = getattr(self, \"_p3_usage\", None) or {}\n"
    "        event_id = self.store.append_tool_event(\n"
    "            session_id, tc_id, name, args,\n"
    "            prompt_tokens=_p3u.get(\"prompt_tokens\"),\n"
    "            completion_tokens=_p3u.get(\"completion_tokens\"),\n"
    "            total_tokens=_p3u.get(\"total_tokens\"),\n"
    "            agent=getattr(self, \"_p3_agent\", None))\n"
)

HUNKS = [
    (os.path.join("hive_agent", "schema.sql"), SCHEMA_MSG_ANCHOR, SCHEMA_MSG_REPL),
    (os.path.join("hive_agent", "schema.sql"), SCHEMA_TOOL_ANCHOR, SCHEMA_TOOL_REPL),
    (os.path.join("hive_agent", "store.py"), STORE_FUNC_ANCHOR, STORE_FUNC_REPL),
    (os.path.join("hive_agent", "store.py"), STORE_CALL_ANCHOR, STORE_CALL_REPL),
    (os.path.join("hive_agent", "store.py"), STORE_TOOL_ANCHOR, STORE_TOOL_REPL),
    (os.path.join("hive_agent", "store.py"), STORE_MSG_ANCHOR, STORE_MSG_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_AGENT_ANCHOR, LOOP_AGENT_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_USAGE_ANCHOR, LOOP_USAGE_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_MSG_ANCHOR, LOOP_MSG_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_TOOL_ANCHOR, LOOP_TOOL_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(root=None):
    root = root or ROOT
    by_file = {}
    for rel, anchor, repl in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl))

    # ---- FAIL-CLOSED: сначала сверяем ВСЕ якоря, потом пишем ----
    plans = []
    for rel, hunks in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % rel)
            return 2
        raw, eol, text = _read(path)
        for i, (anchor, repl) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n != 1:
                print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)" % (rel, i, n))
                return 2
        plans.append((rel, path, eol, text, hunks))

    # ---- запись: LF-норм -> replace -> возврат EOL -> .tmp -> os.replace ----
    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(hunks),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK P3 applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

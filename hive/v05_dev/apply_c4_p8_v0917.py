# -*- coding: utf-8 -*-
"""apply_c4_p8_v0917.py — 0.9.17 P8-бэк: навык ПРИ ЗАДАЧЕ (task_queue.skill).

ТЗ 0.9.17 P8-бэк (ЦИКЛ-4, key_dsf4):
  * task_queue.skill TEXT — ИДЕМПОТЕНТНО через _add_columns (НЕ правкой
    CREATE TABLE в schema_v2.sql: старые БД не пересоздаются):
      - hive_agent/store.py: _bootstrap_p8skill + вызов из Store.__init__;
      - v05_dev/kg_queue.py: колонка в ADD-списке self-heal (_ensure_engine_schema);
  * enqueue(..., skill=None) — колонка в INSERT только при не-None (как role/logic);
  * agent_tab.py: _js_task_create пробрасывает payload.skill в enqueue;
  * hive_agent/agent_loop.py: проброс task.skill -> cfg.skill ДО сужения
    tools_allow и ДО _system_prompt (там cfg.skill уже читается, 0.9.3).

Семантика (эталон v05_dev/apply_crlf_batch_v0917.py):
  bytes -> детект EOL -> LF-норм -> fail-closed (ВСЕ якоря РОВНО 1, иначе
  sys.exit(2) и файл НЕ тронут) -> replace -> возврат EOL -> .tmp -> os.replace.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# =============================== store.py ================================= #
STORE_FUNC_ANCHOR = (
    "def _bootstrap_audit(con: sqlite3.Connection, lock, db_path: str) -> dict:\n"
)
STORE_FUNC_NEW = (
    "# ---------- 0.9.17 P8-бэк: навык при задаче (task_queue.skill) ----------\n"
    "# ТЗ 0.9.17 P8-бэк: колонка добавляется ИДЕМПОТЕНТНО через _add_columns\n"
    "# (НЕ правкой CREATE TABLE в schema_v2.sql: старые БД не пересоздаются).\n"
    "# На hive.db (очереди нет) — no-op, как _bootstrap_p4.\n"
    "_P8_TASK_COLS = ((\"skill\", \"TEXT\"),)\n"
    "\n"
    "\n"
    "def _bootstrap_p8skill(con: sqlite3.Connection, lock, db_path: str) -> dict:\n"
    "    \"\"\"0.9.17 P8-бэк: task_queue.skill (навык задачи). Идемпотентно, no-op на hive.db.\"\"\"\n"
    "    info = {\"applied\": [], \"skipped\": False, \"error\": \"\"}\n"
    "    try:\n"
    "        with lock:\n"
    "            if _table_exists(con, \"task_queue\"):\n"
    "                info[\"applied\"] += [\"task_queue.\" + c for c in\n"
    "                                    _add_columns(con, \"task_queue\", _P8_TASK_COLS)]\n"
    "            if not info[\"applied\"]:\n"
    "                info[\"skipped\"] = True\n"
    "            else:\n"
    "                con.execute(\n"
    "                    \"INSERT INTO schema_meta(key,value) VALUES('schema_p8_version','1') \"\n"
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
    "        self.schema_bootstrap_audit = _bootstrap_audit(self.conn, self._lock,\n"
    "                                                       self.db_path)\n"
)
STORE_CALL_REPL = (
    "        self.schema_bootstrap_audit = _bootstrap_audit(self.conn, self._lock,\n"
    "                                                       self.db_path)\n"
    "        # 0.9.17 P8-бэк: task_queue.skill (идемпотентно, no-op на hive.db).\n"
    "        self.schema_bootstrap_p8skill = _bootstrap_p8skill(self.conn, self._lock,\n"
    "                                                           self.db_path)\n"
)

# ============================== kg_queue.py =============================== #
QUEUE_ADD_ANCHOR = (
    "                (\"retry_after\", \"TEXT\"),\n"
    "            )\n"
)
QUEUE_ADD_REPL = (
    "                (\"retry_after\", \"TEXT\"),\n"
    "                # 0.9.17 P8-бэк: навык задачи (skills/<name>/SKILL.md | legacy yaml)\n"
    "                (\"skill\", \"TEXT\"),\n"
    "            )\n"
)

QUEUE_SIG_ANCHOR = (
    "    def enqueue(self, title: str, prompt: str, level: str = \"basic\", priority: int = 5,\n"
    "                scheduled_at: str | None = None, level_opts: dict | None = None,\n"
    "                max_cost_rub: float | None = None, max_minutes: int | None = None,\n"
    "                role: str | None = None, logic: str | None = None) -> int:\n"
)
QUEUE_SIG_REPL = (
    "    def enqueue(self, title: str, prompt: str, level: str = \"basic\", priority: int = 5,\n"
    "                scheduled_at: str | None = None, level_opts: dict | None = None,\n"
    "                max_cost_rub: float | None = None, max_minutes: int | None = None,\n"
    "                role: str | None = None, logic: str | None = None,\n"
    "                skill: str | None = None) -> int:\n"
)

QUEUE_BODY_ANCHOR = (
    "            if logic is not None:\n"
    "                cols.append(\"logic\"); vals.append(str(logic))\n"
)
QUEUE_BODY_REPL = (
    "            if logic is not None:\n"
    "                cols.append(\"logic\"); vals.append(str(logic))\n"
    "            # 0.9.17 P8-бэк: навык задачи — только при не-None (старая схема\n"
    "            # без колонки skill: поведение прежнее, как у role/logic).\n"
    "            if skill is not None and str(skill).strip():\n"
    "                cols.append(\"skill\"); vals.append(str(skill).strip())\n"
)

# ============================== agent_tab.py ============================== #
TAB_ANCHOR = (
    "        tid = q.enqueue(title, prompt, level=level, priority=priority, scheduled_at=sched,\n"
    "                        level_opts=opts, max_cost_rub=_num(\"max_cost_rub\", True),\n"
    "                        max_minutes=_num(\"max_minutes\"))\n"
)
TAB_REPL = (
    "        tid = q.enqueue(title, prompt, level=level, priority=priority, scheduled_at=sched,\n"
    "                        level_opts=opts, max_cost_rub=_num(\"max_cost_rub\", True),\n"
    "                        max_minutes=_num(\"max_minutes\"),\n"
    "                        # 0.9.17 P8-бэк: навык задачи (пусто = без навыка)\n"
    "                        skill=(str(p.get(\"skill\") or \"\").strip() or None))\n"
)

# ============================= agent_loop.py ============================== #
LOOP_ANCHOR = (
    "        _skill = str(getattr(cfg, \"skill\", \"\") or \"\").strip()\n"
    "        if _skill:\n"
)
LOOP_REPL = (
    "        # 0.9.17 P8-бэк: навык может прийти ИЗ ОЧЕРЕДИ ЗАДАЧ (task_queue.skill) —\n"
    "        # проброс task.skill -> cfg.skill ДО сужения tools_allow и ДО _system_prompt\n"
    "        # (там cfg.skill уже читается, 0.9.3). Нет таблицы/колонки -> навыка нет.\n"
    "        try:\n"
    "            if not str(getattr(cfg, \"skill\", \"\") or \"\").strip() and task_id is not None:\n"
    "                _sk_row = store.query_one(\"SELECT skill FROM task_queue WHERE id=?\",\n"
    "                                          (str(task_id),))\n"
    "                if _sk_row and str(_sk_row).strip():\n"
    "                    cfg.skill = str(_sk_row).strip()\n"
    "        except Exception:  # noqa: BLE001\n"
    "            pass\n"
    "        _skill = str(getattr(cfg, \"skill\", \"\") or \"\").strip()\n"
    "        if _skill:\n"
)

HUNKS = [
    (os.path.join("hive_agent", "store.py"), STORE_FUNC_ANCHOR, STORE_FUNC_REPL),
    (os.path.join("hive_agent", "store.py"), STORE_CALL_ANCHOR, STORE_CALL_REPL),
    (os.path.join("v05_dev", "kg_queue.py"), QUEUE_ADD_ANCHOR, QUEUE_ADD_REPL),
    (os.path.join("v05_dev", "kg_queue.py"), QUEUE_SIG_ANCHOR, QUEUE_SIG_REPL),
    (os.path.join("v05_dev", "kg_queue.py"), QUEUE_BODY_ANCHOR, QUEUE_BODY_REPL),
    (os.path.join("agent_tab.py"), TAB_ANCHOR, TAB_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_ANCHOR, LOOP_REPL),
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
    print("OK P8-backend applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

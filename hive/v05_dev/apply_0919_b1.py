# -*- coding: utf-8 -*-
"""apply_0919_b1.py — HIVE 0.9.19 B1: reaper зомби worker_jobs.

SPEC_0919_alfa.md §8 (B1): worker_jobs не финализируются — 13 'running' у
done-задач, человек видит «воркеры работают», хотя задача закрыта.
FIX: новый метод Dispatcher._reap_wj(): worker_jobs.status='running' у
терминальных задач (done/failed/canceled) -> 'failed' (error='task_terminal_wj_running').
Вызов — каждый тик (_tick_once), best-effort (ошибка не роняет тик).

Файл: v05_dev/kg_dispatcher.py.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

REL = "v05_dev/kg_dispatcher.py"

# hunk 1: вызов в _tick_once (каждый тик)
TICK_ANCHOR = (
    "        self._reap()          # 1) просроченные аренды -> 'new'\n"
    "        self._renew_due()     # 2) продление аренд активных run'ов\n"
)
TICK_REPL = (
    "        self._reap()          # 1) просроченные аренды -> 'new'\n"
    "        self._reap_wj()       # 0.9.19 B1: зомби worker_jobs (терминальные задачи)\n"
    "        self._renew_due()     # 2) продление аренд активных run'ов\n"
)
TICK_DONE = "0.9.19 B1: зомби worker_jobs"

# hunk 2: определение метода _reap_wj ПЕРЕД _renew_due
METH_ANCHOR = (
    "    def _renew_due(self) -> None:\n"
)
METH_REPL = (
    "    def _reap_wj(self) -> None:\n"
    "        \"\"\"0.9.19 B1 (SPEC §8): worker_jobs 'running' у терминальных задач -> 'failed'.\n"
    "\n"
    "        Движок закрывает задачу (done/failed/canceled), но дочерние проходы\n"
    "        (mid-review/W7/рой) могли остаться 'running' — человек видит зомби-воркеров.\n"
    "        best-effort: любое исключение -> _note_error, тик НЕ падает.\n"
    "        \"\"\"\n"
    "        try:\n"
    "            from kg_queue import _connect as _kq_connect\n"
    "            from kg_queue import now as _kq_now\n"
    "            with _kq_connect(self.queue.db_path) as con:\n"
    "                rows = con.execute(\n"
    "                    \"SELECT w.id, w.task_id FROM worker_jobs w \"\n"
    "                    \"WHERE w.status='running' AND w.task_id IN \"\n"
    "                    \"(SELECT id FROM task_queue \"\n"
    "                    \"WHERE status IN ('done','failed','canceled'))\"\n"
    "                ).fetchall()\n"
    "                if not rows:\n"
    "                    return\n"
    "                ts = _kq_now()\n"
    "                for r in rows:\n"
    "                    con.execute(\n"
    "                        \"UPDATE worker_jobs SET status='failed', error=?, \"\n"
    "                        \"finished_at=? WHERE id=? AND status='running'\",\n"
    "                        (\"task_terminal_wj_running\", ts, r[\"id\"]))\n"
    "                con.commit()\n"
    "            self._journal(int(rows[0][\"task_id\"]), \"wj_reaped\",\n"
    "                          {\"count\": len(rows)})\n"
    "        except Exception as exc:  # noqa: BLE001\n"
    "            self._note_error(\"reap_wj\", exc)\n"
    "\n"
    "    def _renew_due(self) -> None:\n"
)
METH_DONE = "0.9.19 B1 (SPEC §8)"

HUNKS = [
    (REL, TICK_ANCHOR, TICK_REPL, TICK_DONE),
    (REL, METH_ANCHOR, METH_REPL, METH_DONE),
]

main_entry("B1", HUNKS)

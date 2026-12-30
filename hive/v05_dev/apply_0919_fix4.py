# -*- coding: utf-8 -*-
"""apply_0919_fix4.py — HIVE 0.9.19 FIX-4: zombie-reaper (startup + UI).

SPEC_0919_alfa.md §4 (P4): зомби in_progress с истёкшим lease НИКТО не возвращает
в очередь (reaper нет при старте). FIX-4:
  (a) startup-reaper: при start() диспетчера — self._reap() (best-effort);
  (b) UI: задача in_progress с истёкшим lease показывать в task_view.
  (c) kg_queue.lease_expired() — read-only SELECT (для UI-маркера).

Файлы:
  v05_dev/kg_queue.py    — новый метод lease_expired() (read-only)
  v05_dev/kg_dispatcher.py — startup-reaper в start()
  agent_tab.py           — UI-маркер "lease_expired" в _js_task_view

Механика — _apply0919_lib.run_apply (fail-closed, идемпотентность, EOL-aware).
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

# ============================================================ kg_queue.py ===
KQ_REL = "v05_dev/kg_queue.py"

# Вставка метода lease_expired() ПОСЛЕ reap_expired (после "return reaped" L477).
KQ_ANCHOR = (
    "                reaped.append(t)\n"
    "            con.commit()\n"
    "        return reaped\n"
)

KQ_REPL = (
    "                reaped.append(t)\n"
    "            con.commit()\n"
    "        return reaped\n"
    "\n"
    "    def lease_expired(self) -> list[dict]:\n"
    "        \"\"\"0.9.19 FIX-4 (c): read-only — задачи in_progress с истёкшим lease.\n"
    "\n"
    "        Для UI-маркера (agent_tab._js_task_view): человек видит «⚠ lease истёк»\n"
    "        до того, как reaper вернёт задачу в очередь (следующий тик).\n"
    "        \"\"\"\n"
    "        ts = now()\n"
    "        with _connect(self.db_path) as con:\n"
    "            rows = con.execute(\n"
    "                \"SELECT id, title, worker_id, lease_until, attempt \"\n"
    "                \"FROM task_queue WHERE status='in_progress' \"\n"
    "                \"AND lease_until IS NOT NULL AND lease_until < ? ORDER BY id\",\n"
    "                (ts,)).fetchall()\n"
    "        return [dict(r) for r in rows]\n"
)

KQ_DONE = "0.9.19 FIX-4 (c)"

# ==================================================== kg_dispatcher.py ===
KD_REL = "v05_dev/kg_dispatcher.py"

# Startup-reaper: в start() ПОСЛЕ self._tick_thread = th, ДО th.start().
# Якорь = 2 строки (уникальны).
KD_ANCHOR = (
    "            self._tick_thread = th\n"
    "        th.start()\n"
)

KD_REPL = (
    "            self._tick_thread = th\n"
    "        # 0.9.19 FIX-4 (a): startup-reaper — при старте движка немедленно\n"
    "        # вернуть зомби (in_progress с истёкшим lease) в очередь. Без этого\n"
    "        # слоты max_parallel заняты мёртвыми воркерами до первого тика (~1 с).\n"
    "        try:\n"
    "            self._reap()\n"
    "        except Exception:  # noqa: BLE001 — best-effort\n"
    "            pass\n"
    "        th.start()\n"
)

KD_DONE = "0.9.19 FIX-4 (a)"

# ======================================================== agent_tab.py ===
AT_REL = "agent_tab.py"

# UI-маркер: в return _js_task_view добавить "lease_expired".
# Якорь = L2625-2627 (уникальные строки).
AT_ANCHOR = (
    "                \"has_open_work\": q.has_open_work(), \"agent_running\": running,\n"
    "                \"store_err\": _v05_cache(self).get(\"store_err\", \"\"),\n"
    "                \"engine\": _engine_state(self)}   # 0.9.8 S3 (индикатор движка)\n"
)

AT_REPL = (
    "                \"has_open_work\": q.has_open_work(), \"agent_running\": running,\n"
    "                \"lease_expired\": q.lease_expired(),  # 0.9.19 FIX-4 (c): ⚠ UI\n"
    "                \"store_err\": _v05_cache(self).get(\"store_err\", \"\"),\n"
    "                \"engine\": _engine_state(self)}   # 0.9.8 S3 (индикатор движка)\n"
)

AT_DONE = "0.9.19 FIX-4 (c)"

HUNKS = [
    (KQ_REL, KQ_ANCHOR, KQ_REPL, KQ_DONE),
    (KD_REL, KD_ANCHOR, KD_REPL, KD_DONE),
    (AT_REL, AT_ANCHOR, AT_REPL, AT_DONE),
]

main_entry("FIX-4", HUNKS)

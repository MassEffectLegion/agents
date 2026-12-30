# -*- coding: utf-8 -*-
"""apply_0919_fix6.py — HIVE 0.9.19 FIX-6: hard-set max_parallel (не best-effort).

SPEC_0919_alfa.md §6 (P6, root 2): _sync_max_parallel — best-effort: если движок
стартовал ДО смены уровня, max_parallel может остаться 1. FIX-6: форсировать
disp.max_parallel = max_parallel_for(level) — hard-set + log в UI-ленту.

Файл: agent_api.py (КОРЕНЬ дерева). Метод _sync_max_parallel L546-561.
НЕЙТРАЛЬНО к fix0_api (разные функции: _RANGES vs _sync_max_parallel).
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

REL = "agent_api.py"

# Якорь = тело _sync_max_parallel L553-561 (уникальное).
ANCHOR = (
    "        mp = _m2_max_parallel(level)\n"
    "        try:\n"
    "            cur = getattr(disp, \"max_parallel\", None)\n"
    "            if cur is not None and int(cur) != int(mp):\n"
    "                setattr(disp, \"max_parallel\", mp)\n"
    "        except Exception:  # noqa: BLE001\n"
    "            pass\n"
    "        self._agent_max_parallel = mp\n"
    "        return mp\n"
)

REPL = (
    "        mp = _m2_max_parallel(level)\n"
    "        # 0.9.19 FIX-6 (SPEC §6, P6 root-2): hard-set, не best-effort.\n"
    "        # Если движок стартовал ДО смены уровня (basic->high), max_parallel\n"
    "        # мог остаться 1. Теперь всегда форсируем + log в UI-ленту.\n"
    "        changed = False\n"
    "        try:\n"
    "            cur = getattr(disp, \"max_parallel\", None)\n"
    "            if cur is None or int(cur) != int(mp):\n"
    "                setattr(disp, \"max_parallel\", mp)\n"
    "                changed = True\n"
    "        except Exception:  # noqa: BLE001\n"
    "            pass\n"
    "        self._agent_max_parallel = mp\n"
    "        if changed:\n"
    "            try:\n"
    "                self._agent_events.put({\"type\": \"info\", \"task_id\": None,\n"
    "                                       \"text\": \"0.9.19 FIX-6: max_parallel -> %d (%s)\" % (mp, level)})\n"
    "            except Exception:  # noqa: BLE001\n"
    "                pass\n"
    "        return mp\n"
)

DONE = "0.9.19 FIX-6"

HUNKS = [(REL, ANCHOR, REPL, DONE)]

main_entry("FIX-6", HUNKS)

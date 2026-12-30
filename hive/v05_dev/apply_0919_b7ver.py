# -*- coding: utf-8 -*-
"""apply_0919_b7ver.py — HIVE 0.9.19 B7 + VER: версия без хардкода, APP_VERSION 0.9.19.

SPEC_0919_alfa.md §8 (B7, косметика из live hive.log человека):
  «в логе "(0.8.2 r218; HIVE_DEBUG=0 отключает)" — хардкод старой версии».
Строка лежит в hive_client.py::_wrap_jsapi_logging (НЕ в agent_tab.py) —
проверено file_read: hive_client.py L~766.
VER (ТЗ HTQ 1e0317bd): hive_client.py L53 APP_VERSION "0.9.18" -> "0.9.19"
с комментарием списка фиксов.

ХУНКИ (3):
  hunk#1 hive_client.py  — APP_VERSION 0.9.18 -> 0.9.19 + комментарий списка фиксов
                           (якорь — ПРЕФИКС строки: строка с хвостовыми комментариями
                           очень длинная, голый replace числа запрещён);
  hunk#2 hive_client.py  — лог-строка «(0.8.2 r218; ...)» -> «(%s; ...)» % APP_VERSION
                           (единственный источник истины — APP_VERSION, B7);
  hunk#3 ui/index.html   — статичная метка <span id="hive-ver">v0.9.18</span> -> v0.9.19
                           (иначе до ответа app_version() в шапке висит старая версия).

ПОРЯДОК: запускать ПОСЛЕДНИМ в разрезе SUBTASK 1 — он поднимает APP_VERSION,
который читает лог-строка B7 (hunk#2). Соседи: fix0_ui/fix0_tab/fix1/fix2/
fix5_ui/b4 (якорей не пересекают).

Механика — _apply0919_lib.run_apply (fail-closed, идемпотентность, EOL-aware).
Запуск: python apply_0919_b7ver.py --dry-run
        python apply_0919_b7ver.py [путь_к_дереву]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

HC = "hive_client.py"
HTML = os.path.join("ui", "index.html")

# ------------------------------- hunk #1: APP_VERSION ---------------------- #
# Якорь — ПРЕФИКС строки (до хвостовых комментариев прошлых релизов). Уникален:
# подстрока «# 0.9.18 (HTQ a2b42ef8, senior alfa)» больше нигде не встречается.
A1 = 'APP_VERSION = "0.9.18"  # 0.9.18 (HTQ a2b42ef8, senior alfa): '

R1 = (
    'APP_VERSION = "0.9.19"  # 0.9.19 (HTQ 1e0317bd, senior alfa): FIX-0 max_tokens '
    '1 000 000 во всех 4 местах (kg_settings/agent_api/index.html/agent_tab) + '
    'FIX-1 черновики «Ваш ответ» не сбрасываются + FIX-2 вопросы свёрнуты в '
    '<details> + FIX-3 вопрос => waiting_human и finish_task не закрывает задачу '
    '+ FIX-4 reaper зомби-аренд + FIX-5 allow_extra гейтит доп. воркеров/рой + '
    'FIX-6 hard-set max_parallel + B1 синхронная финализация worker_jobs + '
    'B4 тихий DEBUG-поллинг task_view + B7 версия в логе без хардкода 0.8.2; '
    '# 0.9.18 (HTQ a2b42ef8, senior alfa): '
)
D1 = 'APP_VERSION = "0.9.19"'

# ------------------------------- hunk #2: B7 ------------------------------- #
A2 = ('    log("debug-логирование UI включено (0.8.2 r218; HIVE_DEBUG=0 отключает)", "DEBUG")\n')

R2 = (
    '    # 0.9.19 B7 (SPEC §8): версия в строке лога — из APP_VERSION, а не хардкод\n'
    '    # «0.8.2 r218» (в hive.log человек годами читал устаревшую версию UI).\n'
    '    log("debug-логирование UI включено (%s; HIVE_DEBUG=0 отключает)"\n'
    '        % (APP_VERSION,), "DEBUG")\n'
)
D2 = '    log("debug-логирование UI включено (%s; HIVE_DEBUG=0 отключает)"\n'

# ------------------------------- hunk #3: метка UI ------------------------- #
A3 = '<span id="hive-ver" class="hint">v0.9.18</span>'
R3 = '<span id="hive-ver" class="hint">v0.9.19</span>'  # 0.9.19 (HTQ 1e0317bd)
D3 = '<span id="hive-ver" class="hint">v0.9.19</span>'

HUNKS = [(HC, A1, R1, D1), (HC, A2, R2, D2), (HTML, A3, R3, D3)]

if __name__ == "__main__":
    main_entry("B7+VER", HUNKS)

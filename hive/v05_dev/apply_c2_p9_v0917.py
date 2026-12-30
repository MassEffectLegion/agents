# -*- coding: utf-8 -*-
"""apply_c2_p9_v0917.py — 0.9.17 P9(б)+(в) (ЦИКЛ-2, key_dsf4): регистрация
report_to_human + системный промпт + task_id в ctx.

Ханки (все — anchor-patch, fail-closed, R-A):
  hive_agent/agent_loop.py  H1: _REPORT_PROMPT_BLOCK + SYSTEM_PROMPT += блок (P9в)
                            H2: _system_prompt(): return text + _REPORT_PROMPT_BLOCK
                                (YAML-промт режим×роль тоже получает правило)
                            H3: ctx += "task_id": self.task_id (нужен report_to_human)
  hive_agent/tools/__init__.py H4: from . import report_tools
                               H5: _CALLABLES["report_to_human"]
  hive_agent/tools.json      H6: OpenAI-схема report_to_human (append в конец массива)

Новый файл hive_agent/tools/report_tools.py кладётся отдельно (не этим скриптом).
EOL: agent_loop.py / tools/__init__.py / tools.json = LF (проверяется по bytes).
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# ---------------------------- agent_loop.py -------------------------------- #
H1_ANCHOR = (
    '- Заверши задачу коротким итогом: что сделано, где результат."""\n'
    '\n'
    '\n'
    'class StopRequested(Exception):\n'
)
H1_REPL = (
    '- Заверши задачу коротким итогом: что сделано, где результат."""\n'
    '\n'
    '# 0.9.17 P9(в): правило отчёта человеку. Добавляется и к встроенному SYSTEM_PROMPT,\n'
    '# и к YAML-промту (см. _system_prompt: return text + _REPORT_PROMPT_BLOCK) — иначе\n'
    '# при загрузке YAML-промта режим×роль правило терялось бы.\n'
    '_REPORT_PROMPT_BLOCK = (\n'
    '    "\\n\\n# ОТЧЁТ ЧЕЛОВЕКУ (0.9.17 P9)\\n"\n'
    '    "- По завершении задачи ВСЕГДА вызывай report_to_human(text=<итог: что сделано, "\n'
    '    "где результат>, kind=\\"report\\") — итог попадёт человеку в панель «Вопросы» "\n'
    '    "(human_request). Обычный текст ответа НЕ заменяет report_to_human.\\n"\n'
    '    "- Нужно решение или ответ человека — report_to_human(text=<вопрос>, "\n'
    '    "kind=\\"question\\"): инструмент запишет вопрос в human_request и подождёт ответ "\n'
    '    "до 300 с. Не выдумывай ответ за человека.\\n"\n'
    ')\n'
    'SYSTEM_PROMPT = SYSTEM_PROMPT + _REPORT_PROMPT_BLOCK\n'
    '\n'
    '\n'
    'class StopRequested(Exception):\n'
)

H2_ANCHOR = (
    '        return text\n'
    '\n'
    '    def _quality_review_enabled(self) -> bool:\n'
)
H2_REPL = (
    '        # 0.9.17 P9(в): правило report_to_human добавляется к ЛЮБОМУ промту\n'
    '        # (YAML режим×роль тоже) — иначе оно терялось бы при загрузке YAML.\n'
    '        return text + _REPORT_PROMPT_BLOCK\n'
    '\n'
    '    def _quality_review_enabled(self) -> bool:\n'
)

H3_ANCHOR = (
    '        ctx = {"cfg": self.cfg, "store": self.store, "api": self.api,\n'
    '               "session_id": session_id, "step": step, "tool_call_id": tc_id,\n'
)
H3_REPL = (
    '        ctx = {"cfg": self.cfg, "store": self.store, "api": self.api,\n'
    '               "session_id": session_id, "step": step, "tool_call_id": tc_id,\n'
    '               # 0.9.17 P9: task_id — чтобы report_to_human писал human_request.task_id\n'
    '               "task_id": self.task_id,\n'
)

# ------------------------- tools/__init__.py ------------------------------- #
H4_ANCHOR = (
    '# v0.5.2 (1f2e9eab s6): финализация задачи (замечание F человека)\n'
    'from . import finalize_tool\n'
    'from ..plugins import loader as _plugin_loader\n'
)
H4_REPL = (
    '# v0.5.2 (1f2e9eab s6): финализация задачи (замечание F человека)\n'
    'from . import finalize_tool\n'
    '# 0.9.17 P9(a): отчёт/вопрос человеку через human_request (report_to_human)\n'
    'from . import report_tools\n'
    'from ..plugins import loader as _plugin_loader\n'
)

H5_ANCHOR = (
    '    # v0.5.2 (1f2e9eab s6): «сделал -> финализировал -> цикл закончился»\n'
    '    "finish_task": finalize_tool.finish_task,\n'
    '}\n'
)
H5_REPL = (
    '    # v0.5.2 (1f2e9eab s6): «сделал -> финализировал -> цикл закончился»\n'
    '    "finish_task": finalize_tool.finish_task,\n'
    '    # 0.9.17 P9(a): отчёт/вопрос человеку (human_request; kind report->info, RISK-1)\n'
    '    "report_to_human": report_tools.report_to_human,\n'
    '}\n'
)

# ----------------------------- tools.json ---------------------------------- #
H6_ANCHOR = (
    '      "required": [\n'
    '        "summary"\n'
    '      ]\n'
    '    }\n'
    '  }\n'
    '}\n'
    ']\n'
)
H6_REPL = (
    '      "required": [\n'
    '        "summary"\n'
    '      ]\n'
    '    }\n'
    '  }\n'
    '},\n'
    '{\n'
    '  "type": "function",\n'
    '  "function": {\n'
    '    "name": "report_to_human",\n'
    '    "description": "0.9.17 P9: сообщить человеку итог задачи (kind=\'report\') или задать '
    'вопрос и дождаться ответа (kind=\'question\'). Пишет в human_request — панель '
    '«Вопросы» в UI. По завершении задачи ВЫЗЫВАЙ ВСЕГДА с итогом.",\n'
    '    "parameters": {\n'
    '      "type": "object",\n'
    '      "properties": {\n'
    '        "text": {\n'
    '          "type": "string",\n'
    '          "description": "текст отчёта (итог: что сделано, где результат) или '
    'вопрос человеку; до 4000 символов"\n'
    '        },\n'
    '        "kind": {\n'
    '          "type": "string",\n'
    '          "enum": [\n'
    '            "report",\n'
    '            "question"\n'
    '          ],\n'
    '          "description": "report = итог задачи (по умолчанию); question = вопрос '
    'человеку с ожиданием ответа до 300 с"\n'
    '        },\n'
    '        "timeout_sec": {\n'
    '          "type": "integer",\n'
    '          "description": "сколько ждать ответ на question, сек (5..600, по умолчанию '
    '300)"\n'
    '        },\n'
    '        "task_id": {\n'
    '          "type": "integer",\n'
    '          "description": "id задачи в task_queue (по умолчанию — текущая задача '
    'цикла)"\n'
    '        }\n'
    '      },\n'
    '      "required": [\n'
    '        "text"\n'
    '      ]\n'
    '    }\n'
    '  }\n'
    '}\n'
    ']\n'
)

HUNKS = [
    (os.path.join("hive_agent", "agent_loop.py"), H1_ANCHOR, H1_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), H2_ANCHOR, H2_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), H3_ANCHOR, H3_REPL),
    (os.path.join("hive_agent", "tools", "__init__.py"), H4_ANCHOR, H4_REPL),
    (os.path.join("hive_agent", "tools", "__init__.py"), H5_ANCHOR, H5_REPL),
    (os.path.join("hive_agent", "tools.json"), H6_ANCHOR, H6_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = b"\r\n" if raw[:400].count(b"\r\n") > 0 else b"\n"
    text = raw.decode("utf-8")
    if eol == b"\r\n":
        text = text.replace("\r\n", "\n")
    return text, eol


def _write(path, text, eol):
    data = text.encode("utf-8")
    if eol == b"\r\n":
        data = data.replace(b"\n", b"\r\n")
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ROOT
    # --- 1) ВСЕ якоря проверяются ДО любой записи (fail-closed) ---
    cache = {}
    plan = []
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % path)
            sys.exit(2)
        if path not in cache:
            cache[path] = _read(path)
        text, eol = cache[path]
        n = text.count(anchor)
        if n != 1:
            print("FAIL якорь %s: count=%d (ожидалось 1) — запись НЕ выполнена"
                  % (rel, n))
            sys.exit(2)
        if text.count(repl) >= 1:
            print("SKIP %s: ханк уже применён" % rel)
            continue
        plan.append((rel, path, anchor, repl))
    if not plan:
        print("OK ничего не применено (всё уже на месте)")
        return
    # --- 2) применяем по файлам, затем пишем .tmp -> os.replace ---
    per_file = {}
    for rel, path, anchor, repl in plan:
        per_file.setdefault(path, []).append((rel, anchor, repl))
    for path, items in per_file.items():
        text, eol = cache[path]
        for rel, anchor, repl in items:
            text = text.replace(anchor, repl, 1)
        _write(path, text, eol)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (os.path.relpath(path, root), len(items),
                 "CRLF" if eol == b"\r\n" else "LF"))


if __name__ == "__main__":
    main()

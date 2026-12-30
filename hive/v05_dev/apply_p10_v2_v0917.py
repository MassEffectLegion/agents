# -*- coding: utf-8 -*-
"""apply_p10_v2_v0917.py — SENIOR (alfa rest#19): P10 по GO человека (ff2efdbb, 29.12 19:2x МСК).

ГО человека (дословно): «Не согласен только с ограничением в макс токены, я сам их
выставляю ведь в настройках, по умолчанию число будет 0.5 миллиона».

Решения сеньора (live-проверены 29.12 ~19:50 МСК, prod-API api.aihive.dfcloud.ru):
  - max_tokens=500000 -> HTTP 200 OK (qwen3.8-flash-df);
  - max_tokens=1048576 -> HTTP 400 (потолок сервера max_total_tokens=524288 —
    сервер сам отклонит с читаемой ошибкой, клиент жёстко не режет);
  - «config.py:797 = 500» из ТЗ = НЕ клиентский config.py (305 стр., валидатора
    НЕТ), а v05_dev/kg_settings.py:797 (server-side, max_steps (1,500)) —
    константа _UNLIMITED_STEPS в agent_loop.py (патч P5 сабов) корректна.

Патч (fail-closed, каждый якорь РОВНО 1 раз, иначе sys.exit(2) без записи):
  1) api_core.py:616        DEFAULT_CONFIG["max_tokens"] 2048 -> 500000
  2) hive_agent/config.py:47   dataclass max_tokens 4096 -> 500000
  3) hive_agent/config.py:209  from_dict default 4096 -> 500000
  4) agent_tab.py:1283       валидатор UI-сохранения: max_tokens 256..262144 ->
                             256..1048576 (человек выставляет сам; потолок
                             сервера 524288 — сервер ответит читаемой ошибкой)
  5) agent_tab.py:1370       settings_get default 4096 -> 500000
  6) agent_tab.py:3335       Tk-диалог (console) default 4096 -> 500000
  7) ui/agent.js:52/329/765  JS-fallback'ы 4096 -> 500000 (3 вхождения, по якорю)
НЕ ТРОГАЕТСЯ: set-max-tokens (Лимиты воркеров, cap 200000 server-side) — это
отдельная механика finish-задач, не «макс. токенов агента».

Существующее значение 2048 у пользователя СОХРАНЯЕТСЯ (P1-миграция, ЦИКЛ-2).

Запуск: python v05_dev/apply_p10_v2_v0917.py [ROOT]
"""
from __future__ import annotations

import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# (relpath, [(label, anchor, replacement), ...])
FILES = [
    ("api_core.py", [
        ("DEFAULT_CONFIG max_tokens 2048 -> 500000 (GO человека: дефолт 0.5M)",
         "    \"gen_model\": \"qwen-image-2.1-turbo-df\",\n"
         "    \"max_tokens\": 2048,\n"
         "    \"temperature\": 0.7,\n",
         "    \"gen_model\": \"qwen-image-2.1-turbo-df\",\n"
         "    \"max_tokens\": 500000,  # 0.9.17 P10 (GO человека ff2efdbb): дефолт 0.5M; live: prod-API 200 @500k\n"
         "    \"temperature\": 0.7,\n"),
    ]),
    (os.path.join("hive_agent", "config.py"), [
        ("dataclass max_tokens 4096 -> 500000",
         "    max_tokens: int = 4096\n",
         "    max_tokens: int = 500000  # 0.9.17 P10 (GO человека ff2efdbb): дефолт 0.5M\n"),
        ("from_dict default 4096 -> 500000",
         "        c.max_tokens = int(agent.get(\"max_tokens\", 4096))\n",
         "        c.max_tokens = int(agent.get(\"max_tokens\", 500000))\n"),
    ]),
    ("agent_tab.py", [
        ("валидатор: max_tokens потолок 262144 -> 1048576 (человек выставляет сам)",
         "    for key, lo, hi in ((\"max_steps\", 1, 300), (\"max_tokens\", 256, 262144),\n",
         "    for key, lo, hi in ((\"max_steps\", 1, 300), (\"max_tokens\", 256, 1048576),\n"),
        ("settings_get default 4096 -> 500000",
         "        \"max_tokens\": int(agent.get(\"max_tokens\", 4096)),\n",
         "        \"max_tokens\": int(agent.get(\"max_tokens\", 500000)),\n"),
        ("Tk-диалог default 4096 -> 500000",
         "    toks_var = tk.IntVar(value=int(agent_cfg.get(\"max_tokens\", 4096)))\n",
         "    toks_var = tk.IntVar(value=int(agent_cfg.get(\"max_tokens\", 500000)))\n"),
    ]),
    (os.path.join("ui", "agent.js"), [
        ("JS-fallback settings display 4096 -> 500000",
         'if ($("agent-max-tokens")) $("agent-max-tokens").value = s.max_tokens || 4096;\n',
         'if ($("agent-max-tokens")) $("agent-max-tokens").value = s.max_tokens || 500000;\n'),
        ("JS-fallback collectAgentPayload 4096 -> 500000",
         '  max_tokens: ($("agent-max-tokens") && parseInt($("agent-max-tokens").value, 10)) || 4096,\n',
         '  max_tokens: ($("agent-max-tokens") && parseInt($("agent-max-tokens").value, 10)) || 500000,\n'),
        ("JS-fallback save 4096 -> 500000",
         '  max_tokens: parseInt($("agent-max-tokens").value, 10) || 4096,\n',
         '  max_tokens: parseInt($("agent-max-tokens").value, 10) || 500000,\n'),
    ]),
]


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        sys.stderr.write("FAIL: ROOT не найден: %s\n" % root)
        sys.exit(2)

    # 1) fail-closed: ВСЕ якоря проверяются ДО любой записи
    plan = []
    for rel, hunks in FILES:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            sys.stderr.write("FAIL: файл не найден: %s\n" % rel)
            sys.exit(2)
        with io.open(path, "r", encoding="utf-8", newline="") as f:
            src = f.read()
        for label, anchor, repl in hunks:
            n = src.count(anchor)
            if n != 1:
                sys.stderr.write("FAIL: %s: якорь встретился %d раз (нужно 1): %s\n  head=%r\n"
                                 % (rel, n, label, anchor[:100]))
                sys.exit(2)
        plan.append((path, src, rel, hunks))

    # 2) запись (tmp -> os.replace)
    for path, src, rel, hunks in plan:
        out = src
        for label, anchor, repl in hunks:
            out = out.replace(anchor, repl, 1)
            print("  hunk: %s" % label)
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied" % (rel, len(hunks)))
    print("OK P10-v2 (senior): дефолт max_tokens = 500000, потолок 1048576")


if __name__ == "__main__":
    main()

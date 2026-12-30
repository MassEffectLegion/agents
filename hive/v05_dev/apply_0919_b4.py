# -*- coding: utf-8 -*-
"""apply_0919_b4.py — HIVE 0.9.19 B4: DEBUG-поллинг task_view не пишем в файл.

SPEC_0919_alfa.md §8 (BONUS, из live-БД человека):
  «B4: ~95% hive.log = DEBUG-поллинг UI task_view -> уровень DEBUG поллинга
   -> TRACE/выключить».

ROOT (live-сверено в дереве 5ed01204_0918_tree):
  * ui/agent.js: st.tasksTimer = setInterval(loadTasksView(true), 2000) ->
    каждые 2 с вызывается JsApi.task_view();
  * hive_client.py::_wrap_jsapi_logging (0.8.2 r218) логирует КАЖДЫЙ вызов
    UI->Python строкой DEBUG «UI <name>(<args>) -> ok (N ms)»;
    в skip-наборе только {"chat_poll","agent_poll","checker_poll","debug_log"} —
    task_view там НЕТ => 1 строка DEBUG каждые 2 с = ~95% файла hive.log;
  * agent_tab.py::_js_task_view сам НЕ логирует (проверено) — шум даёт обёртка.

FIX (этот скрипт, 2 файла):
  * hive_client.py — task_view добавлен в skip-набор обёртки: DEBUG-строки на
    каждый поллинг БОЛЬШЕ НЕ пишутся в файл;
  * agent_tab.py — новый троттлинг-хелпер _poll_log(self, name, extra="") +
    вызов в начале _js_task_view: одна строка INFO не чаще раза в 60 с
    («UI task_view: поллинг активен (DEBUG-строки подавлены, 0.9.19 B4)»).
    Живость UI в логе видна, шум ушёл.

Семантика (эталон apply_0918_pint.py): bytes -> EOL -> LF-норм -> fail-closed
(ВСЕ якоря РОВНО 1, иначе FAIL + rc 2, файл НЕ тронут) -> replace -> EOL ->
.tmp -> os.replace -> "OK <file> <n> hunk(s) applied (EOL=...)".
--dry-run — показ хунков без записи. Путь дерева — позиционный аргумент.

Запуск:
  python apply_0919_b4.py --dry-run
  python apply_0919_b4.py [путь_к_дереву]   # default 5ed01204_0918_tree
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# ============================== hive_client.py ============================ #
# Hunk 1: task_view -> в skip-набор обёртки (DEBUG-строка на каждый поллинг).
HC_SKIP_ANCHOR = (
    '    skip = {"chat_poll", "agent_poll", "checker_poll", "debug_log"}\n'
)

HC_SKIP_REPL = (
    '    # 0.9.19 B4 (SPEC §8): ~95% hive.log = DEBUG-строка на КАЖДЫЙ поллинг\n'
    '    # task_view (UI опрашивает каждые 2 с). Поллинг-методы в файл на DEBUG не\n'
    '    # пишем; вместо них agent_tab._poll_log() даёт INFO не чаще 1/60 с.\n'
    '    skip = {"chat_poll", "agent_poll", "checker_poll", "debug_log", "task_view"}\n'
)

# ============================== agent_tab.py ============================== #
# Hunk 2: троттлинг-хелпер + вызов в _js_task_view.
AT_VIEW_ANCHOR = (
    'def _js_task_view(self):\n'
    '    """Доска задач + вопросы человека + состояние сна — одним вызовом."""\n'
    '    try:\n'
    '        q, store, _db = _v05_queue(self)\n'
)

AT_VIEW_REPL = (
    '# 0.9.19 B4 (SPEC §8): ~95% hive.log = DEBUG-поллинг UI task_view (каждые 2 с).\n'
    '# Поллинг-вызовы больше НЕ пишутся в файл на DEBUG (hive_client.\n'
    '# _wrap_jsapi_logging: task_view в skip-наборе); вместо них — одна строка INFO\n'
    '# не чаще раза в 60 с: живость UI в логе видна, шум ушёл.\n'
    '_POLL_LOG_LAST = {}\n'
    '_POLL_LOG_EVERY = 60.0\n'
    '\n'
    '\n'
    'def _poll_log(self, name, extra=""):\n'
    '    """0.9.19 B4: троттлинг лога поллинг-методов (INFO не чаще 1/60 с)."""\n'
    '    try:\n'
    '        now = time.time()\n'
    '        if now - float(_POLL_LOG_LAST.get(name, 0.0)) < _POLL_LOG_EVERY:\n'
    '            return False\n'
    '        _POLL_LOG_LAST[name] = now\n'
    '        self.svc.log("UI %s: поллинг активен (DEBUG-строки подавлены, 0.9.19 B4)%s"\n'
    '                     % (name, (" " + str(extra)) if extra else ""), "INFO")\n'
    '        return True\n'
    '    except Exception:  # noqa: BLE001\n'
    '        return False\n'
    '\n'
    '\n'
    'def _js_task_view(self):\n'
    '    """Доска задач + вопросы человека + состояние сна — одним вызовом."""\n'
    '    try:\n'
    '        _poll_log(self, "task_view")   # 0.9.19 B4: INFO не чаще 1/60 с\n'
    '        q, store, _db = _v05_queue(self)\n'
)

HUNKS = [
    (os.path.join("hive_client.py"), HC_SKIP_ANCHOR, HC_SKIP_REPL),
    (os.path.join("agent_tab.py"), AT_VIEW_ANCHOR, AT_VIEW_REPL),
]

DONE_MARKER = "0.9.19 B4"


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.19 B4: DEBUG-поллинг task_view не пишем в файл (fail-closed apply)")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.18 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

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
        if text.count(DONE_MARKER) >= 1 and all(text.count(an) == 0 for an, _ in hunks):
            print("ALREADY OK %s: %s уже применён" % (rel.replace(os.sep, "/"), DONE_MARKER))
            continue
        for i, (anchor, repl) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n != 1:
                print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)"
                      % (rel.replace(os.sep, "/"), i, n))
                return 2
        plans.append((rel, path, eol, text, hunks))

    if not plans:
        print("ALREADY OK B4: все правки уже в дереве, запись не требуется")
        return 0

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK B4: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (len(HUNKS), len(plans)))
        return 0

    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        for anchor, repl in hunks:
            if new.count(anchor) != 0:
                print("FAIL %s: якорь остался после замены" % rel.replace(os.sep, "/"))
                return 2
        if new.count(DONE_MARKER) < 1:
            print("FAIL %s: маркер %s не появился" % (rel.replace(os.sep, "/"), DONE_MARKER))
            return 2
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(hunks),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK B4 applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

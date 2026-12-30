# -*- coding: utf-8 -*-
"""apply_0919_fix0_tab.py — HIVE 0.9.19 FIX-0 (agent_tab.py): 1048576 -> 1000000.

SPEC_0919_alfa.md §0 (P0): «унифицировать во ВСЕХ трёх местах = 256..1000000
(+ agent_tab.py:1291 уже (256,1048576) — оставить 1000000)».
Стык FIX-0 (coord 1e0317bd): значение строго 1000000 во всех 4 местах.

ЯКОРЬ — строка кортежа диапазонов в _js_agent_settings_set:
    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 1048576),
(в файле есть и другие 1048576? нет — но голый replace числа всё равно
запрещён: якорим строку целиком).

Идемпотентность: если якорь не найден, но строка с ("max_tokens", 256, 1000000)
присутствует ровно 1 раз -> «ALREADY OK» + rc 0.

Семантика (эталон apply_0918_pint.py): bytes -> EOL -> LF-норм -> fail-closed
(ВСЕ якоря РОВНО 1, иначе FAIL + rc 2, файл НЕ тронут) -> replace -> EOL ->
.tmp -> os.replace -> "OK <file> <n> hunk(s) applied (EOL=...)".
--dry-run — показ хунков без записи. Путь дерева — позиционный аргумент.

Запуск:
  python apply_0919_fix0_tab.py --dry-run
  python apply_0919_fix0_tab.py [путь_к_дереву]   # default 5ed01204_0918_tree
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# ============================== agent_tab.py ============================== #
AT_ANCHOR = (
    '    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 1048576),\n'
)

AT_REPL = (
    '    # 0.9.19 FIX-0 (SPEC §0, P0): max_tokens 1048576 -> 1000000. Единое\n'
    '    # значение во ВСЕХ 4 местах (kg_settings.py, agent_api.py, ui/index.html,\n'
    '    # agent_tab.py) — стык FIX-0 (coord 1e0317bd).\n'
    '    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 1000000),\n'
)

AT_DONE = (
    '    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 1000000),\n'
)

HUNKS = [
    (os.path.join("agent_tab.py"), AT_ANCHOR, AT_REPL, AT_DONE),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.19 FIX-0 (agent_tab.py): max_tokens 1048576 -> 1000000")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.18 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

    by_file = {}
    for rel, anchor, repl, done in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl, done))

    plans = []
    already = []
    for rel, hunks in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % rel)
            return 2
        raw, eol, text = _read(path)
        todo = []
        for i, (anchor, repl, done) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n == 1:
                todo.append((anchor, repl))
                continue
            if n == 0 and done and text.count(done) == 1:
                already.append("%s hunk#%d" % (rel.replace(os.sep, "/"), i))
                continue
            print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)"
                  % (rel.replace(os.sep, "/"), i, n))
            return 2
        if todo:
            plans.append((rel, path, eol, text, todo))

    for tag in already:
        print("ALREADY OK %s (правка уже применена)" % tag)

    if not plans:
        print("ALREADY OK FIX-0-TAB: правка уже в дереве, запись не требуется")
        return 0

    if a.dry_run:
        for rel, path, eol, text, todo in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(todo),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(todo, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK FIX-0-TAB: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (sum(len(p[4]) for p in plans), len(plans)))
        return 0

    for rel, path, eol, text, todo in plans:
        new = text
        for anchor, repl in todo:
            new = new.replace(anchor, repl, 1)
        for anchor, repl in todo:
            if new.count(anchor) != 0:
                print("FAIL %s: якорь остался после замены" % rel.replace(os.sep, "/"))
                return 2
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(todo),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK FIX-0-TAB applied: %d hunk(s)" % sum(len(p[4]) for p in plans))
    return 0


if __name__ == "__main__":
    sys.exit(main())

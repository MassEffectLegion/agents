# -*- coding: utf-8 -*-
"""apply_0919_fix0_ui.py — HIVE 0.9.19 FIX-0 (UI): max_tokens 200000 -> 1000000.

SPEC_0919_alfa.md §0 (P0): «max_tokens 1M НЕ ПРИМЕНЁН В 0.9.18».
  ui/index.html:506  <input id="set-max-tokens" ... max="200000">
  -> max="1000000"  (единое значение во ВСЕХ 4 местах: kg_settings.py,
     agent_api.py, ui/index.html, agent_tab.py — стык FIX-0 согласован
     координатором: строго 1000000, не 1048576 и не 262144).

ЯКОРЬ — строка ЦЕЛИКОМ с id="set-max-tokens" (НЕ голый max="200000":
в index.html есть и другие max=, а голый replace убил бы чужие поля).

Идемпотентность: если якорь не найден, но строка с max="1000000" и тем же
id присутствует ровно 1 раз -> «ALREADY OK» + rc 0 (повторный прогон = no-op).

Семантика (эталон 5ed01204_0918_work/v05_dev/apply_0918_pint.py):
  bytes -> детект EOL (CRLF/LF) по raw[:4096] -> LF-норм -> fail-closed:
  ВСЕ якоря РОВНО 1 (count != 1 -> print FAIL + return 2, файл НЕ тронут) ->
  replace -> возврат EOL -> .tmp -> os.replace -> print
  "OK <file> <n> hunk(s) applied (EOL=...)".
  --dry-run показывает хунки без записи. Путь дерева — позиционный аргумент.

Запуск:
  python apply_0919_fix0_ui.py --dry-run
  python apply_0919_fix0_ui.py [путь_к_дереву]   # default 5ed01204_0918_tree
Порядок прогона 0.9.19 (мой разрез): fix0_ui -> fix0_tab -> fix1 -> fix2 ->
  fix5_ui -> b4 -> b7ver (b7ver ПОСЛЕДНИМ: он поднимает APP_VERSION).
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# ============================== ui/index.html ============================= #
# Якорь — вся строка поля «Макс. токенов» (id + min + max), чтобы не задеть
# прочие max= в файле.
HTML_ANCHOR = (
    '              <label>Макс. токенов '
    '<input id="set-max-tokens" type="number" min="256" max="200000"></label>\n'
)

HTML_REPL = (
    '              <!-- 0.9.19 FIX-0 (SPEC §0, P0): 200000 -> 1000000. Единое\n'
    '                   значение во ВСЕХ 4 местах (kg_settings.py, agent_api.py,\n'
    '                   ui/index.html, agent_tab.py) — стык FIX-0. -->\n'
    '              <label>Макс. токенов '
    '<input id="set-max-tokens" type="number" min="256" max="1000000"></label>\n'
)

# Маркер «уже применено» (для идемпотентности повторного прогона).
HTML_DONE = (
    '              <label>Макс. токенов '
    '<input id="set-max-tokens" type="number" min="256" max="1000000"></label>\n'
)

HUNKS = [
    (os.path.join("ui", "index.html"), HTML_ANCHOR, HTML_REPL, HTML_DONE),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.19 FIX-0 (UI): max_tokens 200000 -> 1000000 (fail-closed apply)")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.18 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

    by_file = {}
    for rel, anchor, repl, done in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl, done))

    # ---- FAIL-CLOSED: сначала сверяем ВСЕ якоря, потом пишем ----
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
        print("ALREADY OK FIX-0-UI: все правки уже в дереве, запись не требуется")
        return 0

    if a.dry_run:
        for rel, path, eol, text, todo in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(todo),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(todo, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK FIX-0-UI: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (sum(len(p[4]) for p in plans), len(plans)))
        return 0

    # ---- запись: LF-норм -> replace -> возврат EOL -> .tmp -> os.replace ----
    for rel, path, eol, text, todo in plans:
        new = text
        for anchor, repl in todo:
            new = new.replace(anchor, repl, 1)
        # перепроверка после замены: якорь ушёл, маркер появился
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
    print("OK FIX-0-UI applied: %d hunk(s)" % sum(len(p[4]) for p in plans))
    return 0


if __name__ == "__main__":
    sys.exit(main())

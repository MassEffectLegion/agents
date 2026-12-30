# -*- coding: utf-8 -*-
"""apply_0919_fix5_ui.py — HIVE 0.9.19 FIX-5 (UI): чекбокс allow_extra.

SPEC_0919_alfa.md §5 (P5): «воркеры используются, хотя галочка не проставлена».
FIX-5: в форме задачи явный флаг `allow_extra` («разрешить доп. воркеров/рой»,
по умолчанию ВЫКЛ, хранить в level_opts); (a) MID-REVIEW и (b) SUBTEAM гатятся
им в диспетчере.

СТЫК FIX-5 (coord 1e0317bd): имя поля ФИКСИРОВАНО — `level_opts.allow_extra`;
dsf4 читает `opts.allow_extra` в диспетчере (дефолт True при отсутствии).
Этот скрипт пишет ТОЛЬКО UI-сторону:
  * ui/index.html — чекбокс `tk-allow-extra` (дефолт СНЯТ) рядом с «рой доп-агентов»;
  * ui/agent.js — collectTaskPayload(): p.level_opts.allow_extra = !!чекбокс.

Семантика (эталон apply_0918_pint.py): bytes -> EOL -> LF-норм -> fail-closed
(ВСЕ якоря РОВНО 1, иначе FAIL + rc 2, файл НЕ тронут) -> replace -> EOL ->
.tmp -> os.replace -> "OK <file> <n> hunk(s) applied (EOL=...)".
--dry-run — показ хунков без записи. Путь дерева — позиционный аргумент.

Запуск:
  python apply_0919_fix5_ui.py --dry-run
  python apply_0919_fix5_ui.py [путь_к_дереву]   # default 5ed01204_0918_tree
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# ============================== ui/index.html ============================= #
# Hunk 1: чекбокс «разрешить доп. воркеров/рой» (дефолт СНЯТ) — после «роя».
HTML_ANCHOR = (
    '            <label class="check" id="tk-extra-team-row" style="display:none">\n'
    '              <input id="tk-extra-team" type="checkbox">\n'
    '              рой доп-агентов (клоны моделей основных агентов; третья БД)</label>\n'
)

HTML_REPL = (
    '            <label class="check" id="tk-extra-team-row" style="display:none">\n'
    '              <input id="tk-extra-team" type="checkbox">\n'
    '              рой доп-агентов (клоны моделей основных агентов; третья БД)</label>\n'
    '            <!-- 0.9.19 FIX-5 (P5): явный флаг «разрешить доп. воркеров/рой».\n'
    '                 По умолчанию СНЯТ: mid-review и sub_team гатятся им в диспетчере\n'
    '                 (level_opts.allow_extra; имя поля фиксировано — стык FIX-5). -->\n'
    '            <label class="check" id="tk-allow-extra-row">\n'
    '              <input id="tk-allow-extra" type="checkbox">\n'
    '              разрешить доп. воркеров / рой (по умолчанию выкл)</label>\n'
)

# =============================== ui/agent.js ============================== #
# Hunk 2: collectTaskPayload() -> level_opts.allow_extra из чекбокса.
JS_ANCHOR = (
    '      p.level_opts.extra_team = Object.assign({}, (p.level_opts.extra_team || {}),\n'
    '        { enabled: true, size: etSize, mode: "parallel" });\n'
    '    }\n'
    '    return p;\n'
    '  }\n'
)

JS_REPL = (
    '      p.level_opts.extra_team = Object.assign({}, (p.level_opts.extra_team || {}),\n'
    '        { enabled: true, size: etSize, mode: "parallel" });\n'
    '    }\n'
    '    // 0.9.19 FIX-5 (P5): явный флаг «разрешить доп. воркеров/рой» (по умолчанию\n'
    '    // СНЯТ). Имя поля ФИКСИРОВАНО: allow_extra — его читает диспетчер (стык FIX-5).\n'
    '    const aeEl = $("tk-allow-extra");\n'
    '    p.level_opts.allow_extra = !!(aeEl && aeEl.checked);\n'
    '    return p;\n'
    '  }\n'
)

HUNKS = [
    (os.path.join("ui", "index.html"), HTML_ANCHOR, HTML_REPL),
    (os.path.join("ui", "agent.js"), JS_ANCHOR, JS_REPL),
]

DONE_MARKER = "0.9.19 FIX-5"


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.19 FIX-5 (UI): чекбокс tk-allow-extra -> level_opts.allow_extra")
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
        print("ALREADY OK FIX-5-UI: все правки уже в дереве, запись не требуется")
        return 0

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK FIX-5-UI: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (len(HUNKS), len(plans)))
        return 0

    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        for anchor, repl in hunks:
            if anchor not in repl and new.count(anchor) != 0:  # 0.9.19 lib-fix alfa rest#37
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
    print("OK FIX-5-UI applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

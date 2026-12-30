# -*- coding: utf-8 -*-
"""apply_ui_p4_v0917.py — HIVE 0.9.17, P4 (UI): имя агента без слова «НАТО».

Пункт P4 (замечание человека по 0.9.16): поле «имя» основного агента показывало
клиенту «пусто = НАТО» и «автNombre из классификации НАТО».

Цели (якоря сверены file_read по 5ed01204_0916_work, 29.12.2026):
  1) ui/index.html:324-326 (зона <select id="agent-level-mode">, комментарий
     «0.9.8 S5 (0b330c39): ручное имя агента (пусто = НАТО)»):
       placeholder -> «по умолчанию: alfa\\bravo\\charlie (если не введено)»
       title       -> «имя основного агента; если не введено — используется
                       alfa\\bravo\\charlie, и так далее»
  2) ui/agent.js:1840 (JS-комментарий в collectModeOpts):
       «// 0.9.8 S5 (0b330c39): ручное имя агента (пусто = авто НАТО)»
       -> без «НАТО» (слово не должно встречаться в ui/** вообще).

Формат: fail-closed anchor-patch.
  - каждый anchor обязан встречаться РОВНО 1 раз, иначе sys.exit(2) и НИЧЕГО не пишется;
  - запись через .tmp + os.replace (атомарно);
  - контрольный скан ui/** на «НАТО»: осталось в ПАТЧЕНЫХ файлах -> sys.exit(3);
    осталось в НЕпатченых (style.css и т.п.) -> WARN в stderr (не моя зона, но видно).

Запуск:
  python apply_ui_p4_v0917.py [ROOT]
  ROOT по умолчанию = родитель каталога v05_dev (т.е. дерево 0917_work).
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# --------------------------------------------------------------------------- #
# HUNKS: (относительный путь, anchor (дословно), замена)
# --------------------------------------------------------------------------- #
HUNKS = [
    (
        os.path.join("ui", "index.html"),
        '              <!-- 0.9.8 S5 (0b330c39): ручное имя агента (пусто = НАТО) -->\n'
        '              <label class="mode-cell" title="имя основного агента; пусто — автNombre из классификации НАТО">имя <input id="agent-custom-name" type="text" maxlength="24" placeholder="пусто = НАТО"></label>\n',
        '              <!-- 0.9.17 P4: ручное имя агента (пусто = по умолчанию alfa\\bravo\\charlie) -->\n'
        '              <label class="mode-cell" title="имя основного агента; если не введено — используется alfa\\bravo\\charlie, и так далее">имя <input id="agent-custom-name" type="text" maxlength="24" placeholder="по умолчанию: alfa\\bravo\\charlie (если не введено)"></label>\n',
    ),
    (
        os.path.join("ui", "agent.js"),
        '    // 0.9.8 S5 (0b330c39): ручное имя агента (пусто = авто НАТО)\n',
        '    // 0.9.17 P4: ручное имя агента (пусто = по умолчанию alfa/bravo/charlie)\n',
    ),
]

# Контрольный скан: слово «НАТО» клиенту не показывать нигде в ui/**
FORBIDDEN_RX = re.compile(r"НАТО|Нато")
SCAN_EXT = (".html", ".css", ".js")


def _die(code, msg):
    sys.stderr.write("FAIL: %s\n" % msg)
    sys.exit(code)


def scan_ui(root):
    """[(relpath, lineno, line)] — все вхождения «НАТО» в ui/**."""
    ui_dir = os.path.join(root, "ui")
    hits = []
    for dirpath, _dirs, files in os.walk(ui_dir):
        for fn in files:
            if not fn.lower().endswith(SCAN_EXT):
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, root).replace("\\", "/")
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        if FORBIDDEN_RX.search(line):
                            hits.append((rel, i, line.strip()[:160]))
            except Exception as e:  # noqa: BLE001
                hits.append((rel, 0, "read error: %s" % e))
    return hits


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        _die(2, "ROOT не найден: %s" % root)

    pre = scan_ui(root)
    print("PRE-SCAN ui/**: «НАТО» найдено вхождений: %d" % len(pre))
    for rel, ln, txt in pre:
        print("  pre  %s:%s  %s" % (rel, ln, txt))

    # --- 1. ПРОВЕРКА ВСЕХ ЯКОРЕЙ ДО ЗАПИСИ (fail-closed) ------------------- #
    plan = []          # [(abs_path, new_text, rel)]
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            _die(2, "файл не найден: %s" % path)
        with open(path, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        n = text.count(anchor)
        if n != 1:
            _die(2, "anchor в %s встречается %d раз (нужно ровно 1): %r"
                 % (rel, n, anchor[:120]))
        plan.append((path, text.replace(anchor, repl, 1), rel))

    # --- 2. ЗАПИСЬ (tmp -> os.replace) ----------------------------------- #
    for path, new, rel in plan:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        os.replace(tmp, path)
        print("OK %s 1 hunk(s) applied" % rel.replace("\\", "/"))

    # --- 3. КОНТРОЛЬНЫЙ СКАН ui/** на «НАТО» ----------------------------- #
    patched = set(r.replace("\\", "/") for _p, _n, r in plan)
    post = scan_ui(root)
    bad = [h for h in post if h[0] in patched]
    other = [h for h in post if h[0] not in patched]
    if bad:
        sys.stderr.write("FAIL: «НАТО» осталось в ПАТЧЕНЫХ файлах (%d):\n  %s\n"
                         % (len(bad), "\n  ".join("%s:%s %s" % h for h in bad)))
        sys.exit(3)
    if other:
        sys.stderr.write("WARN: «НАТО» есть в НЕпатченых файлах ui/** (%d) — "
                         "вне зоны P4, передать координатору:\n  %s\n"
                         % (len(other), "\n  ".join("%s:%s %s" % h for h in other)))
    print("OK scan: в патченых файлах «НАТО» не осталось (всего в ui/**: %d)"
          % len(post))
    print("OK P4 applied: %d hunk(s)" % len(HUNKS))


if __name__ == "__main__":
    main()

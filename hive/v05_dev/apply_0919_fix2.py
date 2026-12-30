# -*- coding: utf-8 -*-
"""apply_0919_fix2.py — HIVE 0.9.19 FIX-2 (P2): вопросы свёрнуты в <details>.

SPEC_0919_alfa.md §2 (P2): «вопросы не сворачиваются + «нельзя создать задачу,
пока не ответил»». ROOT: renderTaskQuestions (agent.js:1889-1923) рендерит текст
вопроса РАЗВЁРНУТЫМ (`<div class="tk-q-text">`), без collapse; панель вопросов
скрадывает форму создания задачи.

FIX-2 (этот скрипт):
  * каждый вопрос = <details class="tk-q"> (СВЁРНУТ по умолчанию);
    summary = «#задачи + kind + время + 1 строка текста»;
    внутри — полный текст + input ответа (черновик FIX-1) + кнопка «Ответить»;
  * счётчик «вопросов: N · новых: M» в заголовке блока (первый child #tk-questions);
  * helper _tkOneLine(s, n) — обрезка текста вопроса до 1 строки для summary.

СОВМЕСТИМОСТЬ С FIX-1: строка вопроса (row) НЕ переписывается — она просто
оборачивается в <details>; input.tk-ans с data-qid и draft-логика FIX-1 остаются
как есть. Якоря FIX-1 и FIX-2 независимы (общий фрагмент
`box.innerHTML = ""; items.forEach(...)` присутствует дословно и до, и после
любого из двух скриптов) -> порядок прогона fix1/fix2 произволен.

Семантика (эталон apply_0918_pint.py): bytes -> EOL -> LF-норм -> fail-closed
(ВСЕ якоря РОВНО 1, иначе FAIL + rc 2, файл НЕ тронут) -> replace -> EOL ->
.tmp -> os.replace -> "OK <file> <n> hunk(s) applied (EOL=...)".
--dry-run — показ хунков без записи. Путь дерева — позиционный аргумент.

Запуск:
  python apply_0919_fix2.py --dry-run
  python apply_0919_fix2.py [путь_к_дереву]   # default 5ed01204_0918_tree
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# =============================== ui/agent.js ============================== #
# Hunk 1: helper «одна строка» + вход в renderTaskQuestions.
JS_HELPER_ANCHOR = (
    '  function renderTaskQuestions(items) {\n'
    '    const box = $("tk-questions");\n'
)

JS_HELPER_REPL = (
    '  // 0.9.19 FIX-2 (P2): краткая строка вопроса для <summary> (1 строка, <=80 симв.).\n'
    '  function _tkOneLine(s, n) {\n'
    '    const t = String(s == null ? "" : s).replace(/\\s+/g, " ").trim();\n'
    '    const lim = n || 80;\n'
    '    return t.length > lim ? t.slice(0, lim) + "…" : t;\n'
    '  }\n'
    '\n'
    '  function renderTaskQuestions(items) {\n'
    '    const box = $("tk-questions");\n'
)

# Hunk 2: счётчик вопросов/новых в заголовке блока (перед циклом рендера).
JS_COUNT_ANCHOR = (
    '    box.innerHTML = "";\n'
    '    items.forEach((it) => {\n'
    '      const row = document.createElement("div");\n'
    '      row.className = "set-pending-row";\n'
)

JS_COUNT_REPL = (
    '    box.innerHTML = "";\n'
    '    // 0.9.19 FIX-2 (P2): счётчик «вопросов / новых» в заголовке блока.\n'
    '    const _newCnt = items.filter((x) => !((x.status === "answered") || x.answered_at ||\n'
    '      x.human_response || x.answer)).length;\n'
    '    const _hdr = document.createElement("div");\n'
    '    _hdr.className = "tk-q-counter hint";\n'
    '    _hdr.textContent = "вопросов: " + items.length + " · новых: " + _newCnt;\n'
    '    box.appendChild(_hdr);\n'
    '    items.forEach((it) => {\n'
    '      const row = document.createElement("div");\n'
    '      row.className = "set-pending-row";\n'
)

# Hunk 3: обернуть строку вопроса в <details class="tk-q"> (свёрнут).
JS_WRAP_ANCHOR = (
    '      box.appendChild(row);\n'
    '    });\n'
    '  }\n'
    '\n'
    '  // 0.9.14 п.5 (HR 2ad4c479): мини-бейджи ролей участников задачи.\n'
)

JS_WRAP_REPL = (
    '      // 0.9.19 FIX-2 (P2): каждый вопрос — <details class="tk-q"> (СВЁРНУТ по\n'
    '      // умолчанию). summary: #задачи + kind + время + 1 строка текста; внутри —\n'
    '      // полный текст + input ответа (черновик FIX-1) + кнопка «Ответить».\n'
    '      const _det = document.createElement("details");\n'
    '      _det.className = "tk-q";\n'
    '      _det.dataset.qid = String(it.id == null ? "" : it.id);\n'
    '      const _sum = document.createElement("summary");\n'
    '      _sum.innerHTML = "<strong>#" + esc(it.task_id == null ? "-" : it.task_id) + "</strong> " +\n'
    '        esc(_kindLbl[it.kind] || it.kind || "question") + " · " + esc(it.created_at || "") +\n'
    '        \' <span class="pending-meta">\' + esc(_tkOneLine(it.quest || "")) + "</span>";\n'
    '      _det.appendChild(_sum);\n'
    '      _det.appendChild(row);\n'
    '      box.appendChild(_det);\n'
    '    });\n'
    '  }\n'
    '\n'
    '  // 0.9.14 п.5 (HR 2ad4c479): мини-бейджи ролей участников задачи.\n'
)

HUNKS = [
    (os.path.join("ui", "agent.js"), JS_HELPER_ANCHOR, JS_HELPER_REPL),
    (os.path.join("ui", "agent.js"), JS_COUNT_ANCHOR, JS_COUNT_REPL),
    (os.path.join("ui", "agent.js"), JS_WRAP_ANCHOR, JS_WRAP_REPL),
]

DONE_MARKER = "0.9.19 FIX-2"


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.19 FIX-2 (P2): вопросы в <details> (fail-closed apply)")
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
        print("ALREADY OK FIX-2: все правки уже в дереве, запись не требуется")
        return 0

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK FIX-2: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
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
    print("OK FIX-2 applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

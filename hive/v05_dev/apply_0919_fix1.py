# -*- coding: utf-8 -*-
"""apply_0919_fix1.py — HIVE 0.9.19 FIX-1 (P1): поле «Ваш ответ» не сбрасывается.

SPEC_0919_alfa.md §1 (P1): «поле «Ваш ответ» сбрасывается за ~2 сек».
ROOT: ui/agent.js:1729-1738 — st.tasksTimer = setInterval(loadTasksView(true), 2000);
loadTasksView -> renderTasksView -> renderTaskQuestions (L1881): L1888
`box.innerHTML = ""` + полная перерисовка строк; input `.tk-ans` (L1908)
создаётся заново каждый тик -> введённый текст уничтожается.

FIX-1 (этот скрипт):
  * st.tkAnsDrafts = {} — черновики по id human_request;
  * ДО `box.innerHTML = ""` снимаем значения всех input.tk-ans в st.tkAnsDrafts;
  * запоминаем активный input (document.activeElement) + позицию каретки;
  * после создания input возвращаем input.value из черновика, вешаем input-хендлер
    (черновик живёт и между тиками), возвращаем фокус и каретку;
  * после успешного «Ответить» черновик удаляем.

СОВМЕСТИМОСТЬ С FIX-2 (apply_0919_fix2.py): FIX-2 оборачивает строку вопроса в
<details class="tk-q"> и НЕ трогает ни один из якорей этого скрипта (кроме
общего фрагмента `box.innerHTML = ""; items.forEach(...)` — он остаётся
дословно тем же и после FIX-2). Порядок прогона: fix1 -> fix2 (или наоборот —
якоря независимы).

Семантика (эталон apply_0918_pint.py): bytes -> EOL -> LF-норм -> fail-closed
(ВСЕ якоря РОВНО 1, иначе FAIL + rc 2, файл НЕ тронут) -> replace -> EOL ->
.tmp -> os.replace -> "OK <file> <n> hunk(s) applied (EOL=...)".
--dry-run — показ хунков без записи. Путь дерева — позиционный аргумент.

Запуск:
  python apply_0919_fix1.py --dry-run
  python apply_0919_fix1.py [путь_к_дереву]   # default 5ed01204_0918_tree
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# =============================== ui/agent.js ============================== #
# Hunk 1: состояние черновиков в st (рядом с confirms/humans).
JS_ST_ANCHOR = (
    "  const st = { workdirs: [], dirty: false, settingsCfgPath: '', running: false, "
    "timer: null, t0: 0, toolRows: {},\n"
    "               confirms: {}, humans: {} };  // v0.3.4: confirms; "
    "v0.3.7: humans (hid -> {row, iv, deadline})\n"
)

JS_ST_REPL = (
    "  const st = { workdirs: [], dirty: false, settingsCfgPath: '', running: false, "
    "timer: null, t0: 0, toolRows: {},\n"
    "               confirms: {}, humans: {}, tkAnsDrafts: {} };  "
    "// v0.3.4: confirms; v0.3.7: humans (hid -> {row, iv, deadline}); "
    "0.9.19 FIX-1: tkAnsDrafts (черновики ответов)\n"
)

# Hunk 2: снять черновики ДО box.innerHTML = "" (плюс запомнить фокус/каретку).
JS_SAVE_ANCHOR = (
    '    box.innerHTML = "";\n'
    '    items.forEach((it) => {\n'
    '      const row = document.createElement("div");\n'
    '      row.className = "set-pending-row";\n'
)

JS_SAVE_REPL = (
    '    // 0.9.19 FIX-1 (P1): поллинг task_view (2 с) перерисовывает блок вопросов\n'
    '    // целиком -> введённый, но не отправленный текст «Ваш ответ» исчезал.\n'
    '    // Снимаем черновики ДО box.innerHTML="" и возвращаем их после создания input.\n'
    '    st.tkAnsDrafts = st.tkAnsDrafts || {};\n'
    '    const _act = document.activeElement;\n'
    '    const _actIsAns = !!(_act && _act.classList && _act.classList.contains("tk-ans"));\n'
    '    const _actId = _actIsAns ? String(_act.dataset.qid == null ? "" : _act.dataset.qid) : "";\n'
    '    const _selStart = (_actIsAns && typeof _act.selectionStart === "number") ? _act.selectionStart : null;\n'
    '    const _selEnd = (_actIsAns && typeof _act.selectionEnd === "number") ? _act.selectionEnd : null;\n'
    '    box.querySelectorAll("input.tk-ans").forEach((iv) => {\n'
    '      const qid = String(iv.dataset.qid == null ? "" : iv.dataset.qid);\n'
    '      if (!qid) return;\n'
    '      const val = String(iv.value || "");\n'
    '      if (val) st.tkAnsDrafts[qid] = val; else delete st.tkAnsDrafts[qid];\n'
    '    });\n'
    '    box.innerHTML = "";\n'
    '    items.forEach((it) => {\n'
    '      const row = document.createElement("div");\n'
    '      row.className = "set-pending-row";\n'
)

# Hunk 3: input получает data-qid (ключ черновика = id human_request).
JS_INPUT_ANCHOR = (
    "          : '<input type=\"text\" class=\"tk-ans\" placeholder=\"Ваш ответ\">' +\n"
    "            ' <button class=\"btn-primary tk-answer\" type=\"button\">Ответить</button>');\n"
)

JS_INPUT_REPL = (
    "          : '<input type=\"text\" class=\"tk-ans\" data-qid=\"' + esc(it.id) +\n"
    "            '\" placeholder=\"Ваш ответ\">' +\n"
    "            ' <button class=\"btn-primary tk-answer\" type=\"button\">Ответить</button>');\n"
)

# Hunk 4: вернуть черновик в поле + фокус/каретка (перед навешиванием кнопки).
JS_RESTORE_ANCHOR = (
    '      const _ansBtn = row.querySelector(".tk-answer");\n'
    '      if (_ansBtn) _ansBtn.addEventListener("click", async () => {\n'
)

JS_RESTORE_REPL = (
    '      // 0.9.19 FIX-1: вернуть черновик в поле + не сбрасывать фокус/каретку.\n'
    '      const _iv0 = row.querySelector(".tk-ans");\n'
    '      if (_iv0) {\n'
    '        const _qid0 = String(it.id == null ? "" : it.id);\n'
    '        if (st.tkAnsDrafts[_qid0]) _iv0.value = st.tkAnsDrafts[_qid0];\n'
    '        _iv0.addEventListener("input", () => {\n'
    '          const v = String(_iv0.value || "");\n'
    '          if (v) st.tkAnsDrafts[_qid0] = v; else delete st.tkAnsDrafts[_qid0];\n'
    '        });\n'
    '        if (_actId && _actId === _qid0) {\n'
    '          try {\n'
    '            _iv0.focus();\n'
    '            if (_selStart != null && _selEnd != null) _iv0.setSelectionRange(_selStart, _selEnd);\n'
    '          } catch (e) { /* фокус — best-effort, не ломаем рендер */ }\n'
    '        }\n'
    '      }\n'
    '      const _ansBtn = row.querySelector(".tk-answer");\n'
    '      if (_ansBtn) _ansBtn.addEventListener("click", async () => {\n'
)

# Hunk 5: после успешной отправки черновик больше не нужен.
JS_CLEAR_ANCHOR = (
    '        tasksHint("ответ передан агенту");\n'
    '        loadTasksView(true);\n'
)

JS_CLEAR_REPL = (
    '        tasksHint("ответ передан агенту");\n'
    '        delete st.tkAnsDrafts[String(it.id == null ? "" : it.id)];   // 0.9.19 FIX-1\n'
    '        loadTasksView(true);\n'
)

HUNKS = [
    (os.path.join("ui", "agent.js"), JS_ST_ANCHOR, JS_ST_REPL),
    (os.path.join("ui", "agent.js"), JS_SAVE_ANCHOR, JS_SAVE_REPL),
    (os.path.join("ui", "agent.js"), JS_INPUT_ANCHOR, JS_INPUT_REPL),
    (os.path.join("ui", "agent.js"), JS_RESTORE_ANCHOR, JS_RESTORE_REPL),
    (os.path.join("ui", "agent.js"), JS_CLEAR_ANCHOR, JS_CLEAR_REPL),
]

# Маркер «уже применено» (идемпотентность повторного прогона).
DONE_MARKER = "0.9.19 FIX-1"


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.19 FIX-1 (P1): черновик ответа не сбрасывается (fail-closed apply)")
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
        # идемпотентность: маркер уже есть, а якорей нет -> no-op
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
        print("ALREADY OK FIX-1: все правки уже в дереве, запись не требуется")
        return 0

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK FIX-1: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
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
    print("OK FIX-1 applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

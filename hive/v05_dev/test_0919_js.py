# -*- coding: utf-8 -*-
"""test_0919_js.py — HIVE 0.9.19: JS-гейт + маркеры FIX-0/1/2/5/B4/B7.

ЧТО ПРОВЕРЯЕТ (после прогона apply_0919_*.py по дереву):
  A) ПАРС/БАЛАНС ui/agent.js (подход js_gate.py 0.9.15):
     esprima.parseScript -> иначе node --check -> иначе собственный
     сканер баланса скобок (строки/комментарии/regex-литералы учтены).
     Класс бага «мёртвые кнопки» 0.9.14: SyntaxError в agent.js убивает ВСЕ
     click-хендлеры.
  B) МАРКЕРЫ FIX-1 (P1, черновик ответа): tkAnsDrafts, data-qid, _actId,
     setSelectionRange, delete st.tkAnsDrafts.
  C) МАРКЕРЫ FIX-2 (P2, свёрнутые вопросы): _tkOneLine, tk-q-counter,
     createElement("details"), _det.className = "tk-q", _det.appendChild(row).
  D) МАРКЕРЫ FIX-5 (P5, allow_extra): index.html id="tk-allow-extra",
     agent.js p.level_opts.allow_extra.
  E) FIX-0: index.html max="1000000" у set-max-tokens; agent_tab.py
     ("max_tokens", 256, 1000000); НЕТ max="200000" и НЕТ 1048576.
  F) B4: hive_client.py skip-набор содержит "task_view"; agent_tab.py _poll_log.
  G) B7/VER: hive_client.py APP_VERSION = "0.9.19"; НЕТ хардкода «0.8.2 r218»;
     index.html метка v0.9.19.

ВЫВОД: exit 0 = PASS, 1 = FAIL (печатает, что именно не так).
Запуск:
  python test_0919_js.py [путь_к_дереву]     # default 5ed01204_0918_tree
  python test_0919_js.py --pre               # ДО применения (ожидает FAIL по маркерам)
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")

# ---------------------------------------------------------------- парсер JS --
def _find_parser():
    try:
        import esprima  # noqa: F401
        return "esprima"
    except Exception:
        pass
    if shutil.which("node") or shutil.which("nodejs"):
        return "node"
    return None


def _parse_js(path, parser):
    """-> (ok, detail). parser=None -> только баланс скобок."""
    src = open(path, encoding="utf-8", errors="replace").read()
    if parser == "esprima":
        import esprima
        try:
            esprima.parseScript(src)
            return True, "esprima OK"
        except Exception as e:  # noqa: BLE001
            return False, "esprima: %s" % e
    if parser == "node":
        exe = shutil.which("node") or shutil.which("nodejs")
        r = subprocess.run([exe, "--check", path], capture_output=True, text=True)
        return (r.returncode == 0), ((r.stderr or r.stdout).strip()[:300] or "node --check OK")
    ok, detail = _balance_scan(src)
    return ok, "balance-scan: %s" % detail


def _balance_scan(src):
    """Скан баланса ()[]{} с учётом строк, шаблонов, комментариев и regex.

    Не полноценный парсер (esprima/node лучше), но ловит обрыв функции/скобки —
    именно тот класс дефекта, что убивал click-хендлеры в 0.9.14.
    """
    i, n = 0, len(src)
    stack = []
    pairs = {")": "(", "]": "[", "}": "{"}
    line = 1
    prev_sig = ""          # последний значимый символ (для отличия regex от деления)
    while i < n:
        c = src[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        # комментарии
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            if j < 0:
                return False, "незакрытый блочный комментарий (строка %d)" % line
            line += src.count("\n", i, j)
            i = j + 2
            continue
        # строки
        if c in ("'", '"', "`"):
            q = c
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == q:
                    break
                if src[j] == "\n":
                    line += 1
                    if q != "`":
                        return False, "незакрытая строка %s (строка %d)" % (q, line)
                j += 1
            if j >= n:
                return False, "незакрытая строка %s (строка %d)" % (q, line)
            i = j + 1
            prev_sig = q
            continue
        # regex-литерал (грубая эвристика: после операторов/открывающих скобок)
        if c == "/" and prev_sig in ("", "(", "[", "{", ",", "=", ":", "!", "&",
                                     "|", "?", ";", "+", "-", "*", "%", "<", ">",
                                     "~", "^"):
            j = i + 1
            in_cls = False
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "[":
                    in_cls = True
                elif src[j] == "]":
                    in_cls = False
                elif src[j] == "/" and not in_cls:
                    break
                elif src[j] == "\n":
                    break
                j += 1
            if j < n and src[j] == "/":
                i = j + 1
                while i < n and src[i].isalpha():
                    i += 1
                prev_sig = "/"
                continue
        if c in "([{":
            stack.append((c, line))
            prev_sig = c
            i += 1
            continue
        if c in ")]}":
            if not stack:
                return False, "лишняя закрывающая %s (строка %d)" % (c, line)
            op, oline = stack.pop()
            if op != pairs[c]:
                return False, "несовпадение %s (строка %d) vs %s (строка %d)" % (
                    op, oline, c, line)
            prev_sig = c
            i += 1
            continue
        if not c.isspace():
            prev_sig = c
        i += 1
    if stack:
        op, oline = stack[-1]
        return False, "незакрытая %s (строка %d), всего в стеке %d" % (op, oline, len(stack))
    return True, "скобки сбалансированы"


# ------------------------------------------------------------------ проверки --
def _read(root, rel):
    p = os.path.join(root, rel)
    if not os.path.isfile(p):
        return None
    return open(p, encoding="utf-8", errors="replace").read()


def main(argv=None):
    ap = argparse.ArgumentParser(description="0.9.19: JS-гейт + маркеры FIX-0/1/2/5/B4/B7")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.19 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--pre", action="store_true",
                    help="прогон ДО применения: маркеры ожидаемо отсутствуют")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)

    fails, oks = [], []

    def need(cond, name, detail=""):
        (oks if cond else fails).append("%s%s" % (name, (": " + detail) if detail else ""))

    js = _read(root, os.path.join("ui", "agent.js"))
    html = _read(root, os.path.join("ui", "index.html"))
    hc = _read(root, "hive_client.py")
    at = _read(root, "agent_tab.py")
    for nm, txt in (("ui/agent.js", js), ("ui/index.html", html),
                    ("hive_client.py", hc), ("agent_tab.py", at)):
        if txt is None:
            print("FAIL нет файла: %s" % nm)
            return 1

    # ---- A) парс/баланс agent.js ----
    parser = _find_parser()
    ok, detail = _parse_js(os.path.join(root, "ui", "agent.js"), parser)
    need(ok, "A.agent.js parse (%s)" % (parser or "balance-scan"), detail)

    # ---- B) FIX-1 ----
    for m in ("tkAnsDrafts", 'data-qid', "_actId", "setSelectionRange",
              "delete st.tkAnsDrafts"):
        need(m in js, "B.FIX-1 маркер %r" % m)

    # ---- C) FIX-2 ----
    for m in ("_tkOneLine", "tk-q-counter", 'createElement("details")',
              '_det.className = "tk-q"', "_det.appendChild(row)"):
        need(m in js, "C.FIX-2 маркер %r" % m)

    # ---- D) FIX-5 ----
    need('id="tk-allow-extra"' in html, 'D.FIX-5 index.html id="tk-allow-extra"')
    need("p.level_opts.allow_extra" in js, "D.FIX-5 agent.js level_opts.allow_extra")

    # ---- E) FIX-0 ----
    need('id="set-max-tokens" type="number" min="256" max="1000000"' in html,
         'E.FIX-0 index.html set-max-tokens max="1000000"')
    need('max="200000"' not in html, 'E.FIX-0 index.html НЕТ max="200000"')
    need('("max_tokens", 256, 1000000)' in at,
         'E.FIX-0 agent_tab.py ("max_tokens", 256, 1000000)')
    need("1048576" not in at, "E.FIX-0 agent_tab.py НЕТ 1048576")

    # ---- F) B4 ----
    need('"task_view"' in hc and "skip = {" in hc, "F.B4 hive_client.py task_view в skip")
    need("def _poll_log(" in at, "F.B4 agent_tab.py _poll_log")
    need('_poll_log(self, "task_view")' in at, "F.B4 agent_tab.py вызов _poll_log")

    # ---- G) B7 / VER ----
    need('APP_VERSION = "0.9.19"' in hc, 'G.VER hive_client.py APP_VERSION = "0.9.19"')
    need("0.8.2 r218" not in hc, "G.B7 hive_client.py НЕТ хардкода 0.8.2 r218")
    need('id="hive-ver" class="hint">v0.9.19<' in html,
         "G.VER index.html метка v0.9.19")

    print("=" * 62)
    print(" test_0919_js.py — дерево: %s" % root)
    print(" parser: %s | режим: %s" % (parser or "balance-scan",
                                       "PRE (до применения)" if a.pre else "POST"))
    print("=" * 62)
    for s in oks:
        print("  OK   %s" % s)
    for s in fails:
        print("  FAIL %s" % s)
    print("-" * 62)
    if a.pre:
        print("PRE-режим: маркеры ожидаемо отсутствуют (FAIL'ы = норма).")
        print("PRE: OK=%d FAIL=%d" % (len(oks), len(fails)))
        return 0
    if fails:
        print("FAIL test_0919_js: %d проверк(и) не прошло" % len(fails))
        return 1
    print("PASS test_0919_js: %d проверок OK" % len(oks))
    return 0


if __name__ == "__main__":
    sys.exit(main())

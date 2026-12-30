# -*- coding: utf-8 -*-
"""_apply0919_lib.py — общий ДВИЖОК fail-closed apply для HIVE 0.9.19 (HTQ 1e0317bd).

Зачем: 0918-эталон (apply_0918_pint.py) дублирует ~120 строк механики в каждом
скрипте. Здесь механика вынесена один раз; каждый apply_0919_*.py описывает
только HUNKS и вызывает run_apply(). Поведение — строго как у эталона:

  bytes -> детект EOL (CRLF/LF) по raw[:4096] -> LF-нормализация ->
  FAIL-CLOSED: сверяются ВСЕ якоря ВСЕХ файлов ДО любой записи;
      count(anchor) != 1  -> print "FAIL <файл> hunk#N: anchor count=K" + rc 2,
                             ни один файл на диске НЕ изменён;
      count(anchor) == 0 и count(done) == 1 -> «ALREADY OK» (идемпотентность);
  -> replace -> пост-проверка (маркер появился; якорь исчез, если anchor NOT in repl) ->
  -> возврат EOL -> запись в <file>.tmp -> os.replace (атомарно) ->
  -> print "OK <file> <n> hunk(s) applied (EOL=...)" ; rc 0.

  --dry-run: только сверка якорей + показ хунков, запись НЕ выполняется (rc 0).
  Путь дерева — позиционный аргумент, default 5ed01204_0918_tree.

Свойства (проверяются тестами test_0919_*.py):
  * детерминизм: никаких datetime/рандома/сети/секретов в логике;
  * fail-closed: любое несоответствие якоря = rc!=0 и файл не тронут;
  * идемпотентность: повторный прогон = no-op с отметкой ALREADY OK;
  * EOL-aware: CRLF-файлы не превращаются в LF;
  * атомарность записи: .tmp + os.replace.

Формат HUNKS: список кортежей
  (rel_path, anchor, repl, done_marker)
где done_marker — строка, присутствие которой (ровно 1) означает «правка уже
применена». done_marker=None -> идемпотентность не проверяется (повтор = FAIL,
что тоже безопасно: fail-closed).
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                              # ...\5ed01204_0919_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0918_tree")


def _read(path: str):
    """(raw_bytes, eol, lf_text) — EOL детектится по первым 4 КБ."""
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def _norm(rel: str) -> str:
    return rel.replace(os.sep, "/")


def run_apply(name: str, hunks, argv=None, root_default: str = DEFAULT_ROOT):
    """Применить hunks к дереву root. Возвращает rc (0 = OK/ALREADY OK, 2 = FAIL)."""
    ap = argparse.ArgumentParser(
        description="0.9.19 %s — fail-closed apply (dry-run безопасен)" % name)
    ap.add_argument("root", nargs="?", default=root_default,
                    help="дерево 0.9.18 (default: %s)" % root_default)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

    by_file: dict = {}
    for rel, anchor, repl, done in hunks:
        by_file.setdefault(rel, []).append((anchor, repl, done))

    # ---------------- ЭТАП 1: сверка ВСЕХ якорей (записи ещё не было) --------
    plans, already = [], []
    for rel, hs in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % _norm(rel))
            return 2
        try:
            _raw, eol, text = _read(path)
        except UnicodeDecodeError:
            print("FAIL %s: не UTF-8" % _norm(rel))
            return 2
        todo = []
        for i, (anchor, repl, done) in enumerate(hs, 1):
            n = text.count(anchor)
            if n == 1:
                todo.append((anchor, repl))
                continue
            if n == 0 and done and text.count(done) == 1:
                already.append("%s hunk#%d" % (_norm(rel), i))
                continue
            print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)"
                  % (_norm(rel), i, n))
            return 2
        if todo:
            plans.append((rel, path, eol, text, todo))

    for tag in already:
        print("ALREADY OK %s (правка уже применена)" % tag)
    if not plans:
        print("ALREADY OK %s: все правки уже в дереве, запись не требуется" % name)
        return 0

    # ---------------- ЭТАП 2: dry-run ---------------------------------------
    if a.dry_run:
        for rel, path, eol, text, todo in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (_norm(rel), len(todo), "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(todo, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK %s: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (name, sum(len(p[4]) for p in plans), len(plans)))
        return 0

    # ---------------- ЭТАП 3: запись + пост-проверка ------------------------
    for rel, path, eol, text, todo in plans:
        new = text
        for anchor, repl in todo:
            new = new.replace(anchor, repl, 1)
        for anchor, repl in todo:
            if repl not in new:
                print("FAIL %s: маркер правки не найден после замены" % _norm(rel))
                return 2
            # 0.9.19 lib-fix (alfa rest#37): для insert/expand-hunk'ов якорь
            # является подстрокой repl и остаётся в файле ПО ДИЗАЙНУ —
            # ложное срабатывание. Проверка «якорь исчез» корректна только
            # для replace-hunk'ов (anchor NOT in repl).
            if anchor not in repl and new.count(anchor) != 0:
                print("FAIL %s: якорь остался после замены" % _norm(rel))
                return 2
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (_norm(rel), len(todo), "CRLF" if eol == "\r\n" else "LF"))
    print("OK %s applied: %d hunk(s)" % (name, sum(len(p[4]) for p in plans)))
    return 0


def main_entry(name: str, hunks, root_default: str = DEFAULT_ROOT):
    """Точка входа тонких apply-скриптов: sys.exit(run_apply(...))."""
    sys.exit(run_apply(name, hunks, root_default=root_default))

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patch_selfcheck.py — статическая самопроверка agent_tab_m2.patch (4077ddd8-M2-FIX, FIX-3).

stdlib-only (os/re/sys). Запуск на 1.33 (senior):

    python3 patch_selfcheck.py
    python3 patch_selfcheck.py <patch> <base_053> <etalon>

По умолчанию пути берутся относительно каталога скрипта:
    patch  = <dir>/agent_tab_m2.patch
    base   = <dir>/../4077ddd8_in_m2/agent_tab.py      (staging 0.5.3, 1922 строки)
    etalon = <dir>/../4077ddd8_m2fix/agent_tab.py      (эталон senior'а, 2218 строк)

Что проверяется (инварианты FIX-3):
  1) old_count == #(контекст) + #('-'),  new_count == #(контекст) + #('+')
  2) old_count/new_count из @@-заголовка == фактическим
  3) old-сторона хунка == base[old_start-1 : old_start-1+old_count]   (посимвольно)
  4) new-сторона хунка == etalon[new_start-1 : new_start-1+new_count] (посимвольно)
  5) new_start == old_start + Σ_{j<k}(new_count_j - old_count_j)
  6) Σ(new_count - old_count) == len(etalon) - len(base)
  7) пустая контекстная строка == ровно один пробел (НЕ пустая строка)
  8) '--- a/agent_tab.py' / '+++ b/agent_tab.py' ровно по одному разу, в начале файла
  9) LF (без CR), файл кончается переводом строки

Печатает таблицу по хункам и итог OK / MISMATCH. Код возврата: 0 = OK, 1 = MISMATCH.
"""

import os
import re
import sys

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
HDR_OLD = "--- a/agent_tab.py"
HDR_NEW = "+++ b/agent_tab.py"


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    return raw.decode("utf-8")


def split_lines(text):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def parse_patch(text):
    """-> (lines, hunks, problems). hunk = dict(line, old_start, old_count_hdr,
    new_start, new_count_hdr, body=[(tag, rest), ...])."""
    lines = split_lines(text)
    problems = []

    if "\r" in text:
        problems.append("в файле есть CR (нужен LF)")
    if not text.endswith("\n"):
        problems.append("файл не кончается переводом строки")
    if len(lines) < 2 or lines[0] != HDR_OLD or lines[1] != HDR_NEW:
        problems.append("первые две строки не %r / %r" % (HDR_OLD, HDR_NEW))
    n_old = sum(1 for l in lines if l.startswith("--- "))
    n_new = sum(1 for l in lines if l.startswith("+++ "))
    if n_old != 1 or n_new != 1:
        problems.append("заголовков '--- '/'+++ ' должно быть по одному, найдено %d/%d"
                        % (n_old, n_new))

    hunks = []
    cur = None
    for i, line in enumerate(lines, 1):
        m = HUNK_RE.match(line)
        if m:
            cur = {
                "line": i,
                "old_start": int(m.group(1)),
                "old_count_hdr": int(m.group(2) or 1),
                "new_start": int(m.group(3)),
                "new_count_hdr": int(m.group(4) or 1),
                "body": [],
            }
            hunks.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("--- ") or line.startswith("+++ "):
            continue
        if line == "":
            problems.append("хунк %d (строка %d): ПУСТАЯ строка тела — нужен ровно один пробел"
                            % (len(hunks), i))
            cur["body"].append(("?", ""))
            continue
        tag, rest = line[0], line[1:]
        if tag not in (" ", "+", "-"):
            problems.append("хунк %d (строка %d): неизвестный префикс %r"
                            % (len(hunks), i, tag))
            continue
        cur["body"].append((tag, rest))
    return lines, hunks, problems


def first_diff(a, b):
    """Индекс первого расхождения (или -1)."""
    for i in range(min(len(a), len(b))):
        if a[i] != b[i]:
            return i
    if len(a) != len(b):
        return min(len(a), len(b))
    return -1


def check(hunks, base, etalon, problems):
    rows = []
    delta_sum = 0
    for k, h in enumerate(hunks, 1):
        old_lines = [rest for tag, rest in h["body"] if tag in (" ", "-")]
        new_lines = [rest for tag, rest in h["body"] if tag in (" ", "+")]
        old_count = len(old_lines)
        new_count = len(new_lines)

        ok_cnt = (old_count == h["old_count_hdr"] and new_count == h["new_count_hdr"])
        exp_new_start = h["old_start"] + delta_sum
        ok_start = (exp_new_start == h["new_start"])

        b0 = h["old_start"] - 1
        e0 = h["new_start"] - 1
        old_slice = base[b0:b0 + old_count]
        new_slice = etalon[e0:e0 + new_count]
        ok_old = (old_slice == old_lines)
        ok_new = (new_slice == new_lines)

        if not ok_cnt:
            problems.append("хунк %d: count в заголовке -%d,%d +%d,%d, фактически -%d +%d"
                            % (k, h["old_start"], h["old_count_hdr"],
                               h["new_start"], h["new_count_hdr"], old_count, new_count))
        if not ok_start:
            problems.append("хунк %d: new_start=%d, ожидалось %d (old_start+Σdelta)"
                            % (k, h["new_start"], exp_new_start))
        if not ok_old:
            d = first_diff(old_slice, old_lines)
            problems.append("хунк %d: old-сторона не совпала с базой (первое расхождение "
                            "на смещении %d: база=%r патч=%r)"
                            % (k, d,
                               old_slice[d] if d < len(old_slice) else None,
                               old_lines[d] if d < len(old_lines) else None))
        if not ok_new:
            d = first_diff(new_slice, new_lines)
            problems.append("хунк %d: new-сторона не совпала с эталоном (первое расхождение "
                            "на смещении %d: эталон=%r патч=%r)"
                            % (k, d,
                               new_slice[d] if d < len(new_slice) else None,
                               new_lines[d] if d < len(new_lines) else None))

        rows.append({
            "k": k, "old_start": h["old_start"], "old_count": old_count,
            "new_start": h["new_start"], "new_count": new_count,
            "delta": new_count - old_count,
            "ok_cnt": ok_cnt, "ok_start": ok_start,
            "ok_old": ok_old, "ok_new": ok_new,
        })
        delta_sum += new_count - old_count

    total_delta = len(etalon) - len(base)
    if delta_sum != total_delta:
        problems.append("Σdelta=%d, а len(etalon)-len(base)=%d" % (delta_sum, total_delta))
    return rows, delta_sum, total_delta


def main(argv):
    here = os.path.dirname(os.path.abspath(__file__))
    patch = argv[1] if len(argv) > 1 else os.path.join(here, "agent_tab_m2.patch")
    base_p = argv[2] if len(argv) > 2 else os.path.join(
        here, os.pardir, "4077ddd8_in_m2", "agent_tab.py")
    etal_p = argv[3] if len(argv) > 3 else os.path.join(
        here, os.pardir, "4077ddd8_m2fix", "agent_tab.py")

    for p in (patch, base_p, etal_p):
        if not os.path.isfile(p):
            print("НЕТ ФАЙЛА: %s" % p)
            return 2

    patch_text = read_text(patch)
    base = split_lines(read_text(base_p))
    etalon = split_lines(read_text(etal_p))

    lines, hunks, problems = parse_patch(patch_text)
    rows, delta_sum, total_delta = check(hunks, base, etalon, problems)

    print("patch  : %s (%d строк)" % (patch, len(lines)))
    print("base   : %s (%d строк)" % (base_p, len(base)))
    print("etalon : %s (%d строк)" % (etal_p, len(etalon)))
    print("")
    print("%-3s %-10s %-10s %-10s %-10s %-6s %s" % (
        "#", "old_start", "old_count", "new_start", "new_count", "delta", "сверка"))
    print("-" * 74)
    for r in rows:
        flags = []
        flags.append("cnt" if r["ok_cnt"] else "CNT!")
        flags.append("start" if r["ok_start"] else "START!")
        flags.append("old" if r["ok_old"] else "OLD!")
        flags.append("new" if r["ok_new"] else "NEW!")
        print("%-3d %-10d %-10d %-10d %-10d %+-6d %s" % (
            r["k"], r["old_start"], r["old_count"], r["new_start"],
            r["new_count"], r["delta"], " ".join(flags)))
    print("-" * 74)
    print("хунков: %d   Σdelta=%d   len(etalon)-len(base)=%d" % (
        len(rows), delta_sum, total_delta))
    print("")

    if problems:
        print("MISMATCH (%d замечаний):" % len(problems))
        for p in problems:
            print("  - %s" % p)
        return 1
    print("OK: все 8 инвариантов выполнены (counts, starts, old==base, new==etalon, Σdelta)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

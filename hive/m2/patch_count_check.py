# -*- coding: utf-8 -*-
"""patch_count_check.py — проверка/починка счётчиков хунков в .patch (LF).

Зачем: у `E:\\df_agents\\shared\\artifacts\\4077ddd8_m2\\agent_tab_m2.patch`
при приёмке сбиты count'ы (хунк 3: заявлено +521,17 при 18 new-строках;
хвостовой `@@ -1574,7 +1866,7 @@` при 8 new-строках). `git apply` НЕ прощает
неверные count'ы -> "corrupt patch at line N". Тело правок при этом корректно,
нужно только пересчитать заголовки.

Stdlib-only, без зависимостей.

Запуск:
    python patch_count_check.py agent_tab_m2.patch              :: только отчёт (--check)
    python patch_count_check.py agent_tab_m2.patch --fix        :: починить заголовки (LF)
    python patch_count_check.py agent_loop_m2.patch kg_queue_m2.patch agent_tab_m2.patch

Что делает: для каждого хунка пересчитывает old/new по телу
  ('-' -> только old, '+' -> только new, ' '/пусто -> оба),
old_start оставляет как в исходном заголовке (git ищет место по контексту),
new_start = old_start + накопленная дельта (по первому хунку дельта берётся
из исходного заголовка). Тело файла НЕ изменяется, переводы строк — LF.
"""
from __future__ import annotations

import io
import re
import sys

HDR = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def read_lines(path):
    with io.open(path, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def is_body(line):
    """Строка принадлежит телу хунка?"""
    if line == "":
        return True                       # пустая контекстная строка
    return line[0] in (" ", "+", "-", "\\")


def parse(lines):
    """-> (hunks, errors). hunk: dict с границами тела и фактическими count'ами."""
    hunks = []
    i = 0
    n = len(lines)
    while i < n:
        m = HDR.match(lines[i])
        if not m:
            i += 1
            continue
        h = {"hdr_line": i,
             "old_start": int(m.group(1)),
             "old_cnt": int(m.group(2) if m.group(2) is not None else 1),
             "new_start": int(m.group(3)),
             "new_cnt": int(m.group(4) if m.group(4) is not None else 1),
             "body_from": i + 1}
        j = i + 1
        old = new = 0
        while j < n and is_body(lines[j]):
            # стоп, если это следующий заголовок
            if HDR.match(lines[j]):
                break
            c = lines[j][:1]
            if c == "-":
                old += 1
            elif c == "+":
                new += 1
            elif c == "\\":            # "\ No newline at end of file"
                pass
            else:
                old += 1
                new += 1
            j += 1
        h["body_to"] = j                # exclusive
        h["fact_old"] = old
        h["fact_new"] = new
        hunks.append(h)
        i = j
    return hunks


def check(path):
    lines = read_lines(path)
    hunks = parse(lines)
    if not hunks:
        print("%s: заголовков @@ не найдено" % path)
        return 2
    bad = 0
    print("== %s: %d хунков" % (path, len(hunks)))
    for k, h in enumerate(hunks, 1):
        ok_old = h["old_cnt"] == h["fact_old"]
        ok_new = h["new_cnt"] == h["fact_new"]
        mark = "OK " if (ok_old and ok_new) else "BAD"
        print("  %s h%d  стр.%4d  @@ -%d,%d +%d,%d @@   факт old=%d new=%d"
              % (mark, k, h["hdr_line"] + 1, h["old_start"], h["old_cnt"],
                 h["new_start"], h["new_cnt"], h["fact_old"], h["fact_new"]))
        if not (ok_old and ok_new):
            bad += 1
    print("  итог: %d/%d хунков с корректными count'ами" % (len(hunks) - bad, len(hunks)))
    return 1 if bad else 0


def fix(path):
    lines = read_lines(path)
    hunks = parse(lines)
    if not hunks:
        print("%s: заголовков @@ не найдено — пропуск" % path)
        return 2
    # дельта первого хунка берётся из исходного заголовка (обычно 0)
    delta = hunks[0]["new_start"] - hunks[0]["old_start"]
    out = list(lines)
    changed = 0
    for k, h in enumerate(hunks, 1):
        new_start = h["old_start"] + delta
        new_hdr = "@@ -%d,%d +%d,%d @@" % (h["old_start"], h["fact_old"],
                                           new_start, h["fact_new"])
        old_hdr = lines[h["hdr_line"]]
        # хвостовой текст заголовка (имя функции после @@) сохраняем
        tail = HDR.match(old_hdr)
        rest = old_hdr[tail.end():] if tail else ""
        new_hdr += rest
        if new_hdr != old_hdr:
            out[h["hdr_line"]] = new_hdr
            changed += 1
            print("  h%d стр.%d: %s  ->  %s" % (k, h["hdr_line"] + 1, old_hdr, new_hdr))
        delta += h["fact_new"] - h["fact_old"]
    if changed:
        with io.open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(out) + "\n")
    print("== %s: исправлено заголовков: %d (тело не тронуто, LF)" % (path, changed))
    return 0


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    do_fix = "--fix" in argv
    if not args:
        print(__doc__)
        return 2
    rc = 0
    for p in args:
        r = fix(p) if do_fix else check(p)
        rc = rc or r
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

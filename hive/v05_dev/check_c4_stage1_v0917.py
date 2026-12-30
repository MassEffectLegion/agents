# -*- coding: utf-8 -*-
"""check_c4_stage1_v0917.py — ВЕРИФИКАЦИЯ (read-only) стадии 1 ЦИКЛ-4: P2 + VER.

Зачем: P2 (CONSOLE_BUILD/file_enabled) и VER (APP_VERSION 0.9.17) могут быть
УЖЕ применены в рабочем дереве. Повторный прогон v05_dev/apply_c4_p2_v0917.py
или v05_dev/apply_ver_v0917.py в этом состоянии даёт FAIL anchor count=0
(fail-closed, файл не тронут) и, что ХУЖЕ, в apply_ver падение происходит на
проходе 1 — ДО скана зоны, поэтому проверить «не осталось ли ДРУГИХ значений
0.9.16» прогоном apply_ver уже нельзя. Этот чекер делает ровно проверку, НИЧЕГО
не записывая.

Проверяет:
  A) hive_client.py: маркеры P2 — `CONSOLE_BUILD = sys.stdout is not None`,
     `self.file_enabled = bool(CONSOLE_BUILD)`, гейт `if self.file_enabled:`
     перед записью в файл, и что `print(line)` остался ВНЕ гейта;
  B) hive_client.py: APP_VERSION = "0.9.17" (значение), и что "0.9.16" как
     значение в этой строке нет;
  C) скан ЗОНЫ VER (те же файлы, что в apply_ver_v0917.ZONE_FILES) на остатки
     «0.9.16» — с разделением: ЗНАЧЕНИЕ версии (FAIL) vs исторический
     комментарий (INFO).

Запуск (из корня дерева):
    python v05_dev\\check_c4_stage1_v0917.py
Вывод: строки PASS/FAIL/INFO + итог; exit 0 = всё чисто, exit 2 = есть FAIL.
НИЧЕГО не пишет, не создаёт и не удаляет.
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

OLD_VER = "0.9.16"
NEW_VER = "0.9.17"

# те же файлы зоны, что в apply_ver_v0917.py (существование не обязательно)
ZONE_FILES = [
    "hive_client.py",
    "api_core.py",
    os.path.join("hive_agent", "config.py"),
    os.path.join("ui", "index.html"),
    os.path.join("ui", "agent.js"),
    os.path.join("ui", "app.js"),
    os.path.join("ui", "style.css"),
    os.path.join("ui", "copy.js"),
    os.path.join("ui", "health.js"),
    os.path.join("ui", "debug_log.js"),
]

VER_VALUE_RE = re.compile(
    r'(?i)(?:app_)?version\s*[=:]\s*["\']' + re.escape(OLD_VER) + r'["\']')

# маркеры P2 (ожидаем РОВНО по одному вхождению)
P2_MARKERS = [
    ("CONSOLE_BUILD определение",
     "CONSOLE_BUILD = sys.stdout is not None", 1),
    ("SafeLog.file_enabled",
     "self.file_enabled = bool(CONSOLE_BUILD)", 1),
    ("гейт записи в файл",
     "if self.file_enabled:", 1),
]

fails: list = []
infos: list = []


def _read_lf(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    text = raw.decode("utf-8")
    if eol == "\r\n":
        text = text.replace("\r\n", "\n")
    return text, eol


def main() -> int:
    hc = os.path.join(ROOT, "hive_client.py")
    if not os.path.isfile(hc):
        print("FAIL нет hive_client.py: %s" % hc)
        return 2
    text, eol = _read_lf(hc)
    print("== A) P2 (логи) — hive_client.py (EOL=%s, %d строк)"
          % ("CRLF" if eol == "\r\n" else "LF", len(text.split("\n"))))

    for name, needle, want in P2_MARKERS:
        n = text.count(needle)
        if n == want:
            print("  PASS %s: %d вхожд." % (name, n))
        else:
            fails.append("P2 %s: найдено %d, ожидалось %d" % (name, n, want))
            print("  FAIL %s: найдено %d, ожидалось %d" % (name, n, want))

    # print(line) должен остаться ВНЕ гейта: проверяем, что после блока гейта
    # идёт неквалифицированный print(line) (с отступом 8 пробелов, не 20).
    n_print_out = text.count("\n        try:\n            print(line)\n")
    n_print_in = text.count("\n                try:\n                    print(line)\n")
    if n_print_out >= 1 and n_print_in == 0:
        print("  PASS print(line) вне гейта file_enabled (дубль в консоль)")
    else:
        fails.append("P2: print(line) вне гейта не найден (out=%d in=%d)"
                     % (n_print_out, n_print_in))
        print("  FAIL print(line) вне гейта (out=%d in=%d)"
              % (n_print_out, n_print_in))

    # файловая запись должна быть ТОЛЬКО под гейтом
    n_open = text.count('with open(self.path, "a", encoding="utf-8") as f:')
    n_open_gated = text.count(
        "        if self.file_enabled:\n"
        "            with self._lock:\n"
        "                try:\n"
        "                    with open(self.path, \"a\", encoding=\"utf-8\") as f:")
    if n_open == 1 and n_open_gated == 1:
        print("  PASS запись в hive.log ровно 1 раз и под гейтом file_enabled")
    else:
        fails.append("P2: запись в файл не под гейтом (open=%d gated=%d)"
                     % (n_open, n_open_gated))
        print("  FAIL запись в файл: open=%d gated=%d (ожидалось 1/1)"
              % (n_open, n_open_gated))

    print("== B) VER — APP_VERSION")
    m_new = text.count('APP_VERSION = "%s"' % NEW_VER)
    m_old = text.count('APP_VERSION = "%s"' % OLD_VER)
    if m_new == 1 and m_old == 0:
        print("  PASS APP_VERSION = \"%s\" (1 вхождение), \"%s\" как значение нет"
              % (NEW_VER, OLD_VER))
    else:
        fails.append("VER: APP_VERSION new=%d old=%d (ожидалось 1/0)"
                     % (m_new, m_old))
        print("  FAIL APP_VERSION: \"%s\"=%d, \"%s\"=%d"
              % (NEW_VER, m_new, OLD_VER, m_old))

    print("== C) скан зоны на остатки %s (то же, что делает apply_ver, но без"
          " записи)" % OLD_VER)
    scanned = 0
    for rel in ZONE_FILES:
        p = os.path.join(ROOT, rel)
        if not os.path.isfile(p):
            print("  SKIP нет файла %s" % rel)
            continue
        try:
            t, _ = _read_lf(p)
        except Exception as e:  # noqa: BLE001
            fails.append("не читается %s: %s" % (rel, e))
            print("  FAIL не читается %s: %s" % (rel, e))
            continue
        scanned += 1
        for i, line in enumerate(t.split("\n"), 1):
            if OLD_VER not in line:
                continue
            if VER_VALUE_RE.search(line):
                fails.append("%s:%d значение версии %s" % (rel, i, OLD_VER))
                print("  FAIL %s:%d  %s" % (rel, i, line.strip()[:160]))
            else:
                infos.append("%s:%d" % (rel, i))
    print("  (просканировано файлов: %d)" % scanned)
    if infos:
        print("  INFO исторических упоминаний %s: %d (НЕ патчим — это комменты"
              " прежних релизов)" % (OLD_VER, len(infos)))
    else:
        print("  INFO вхождений %s в зоне нет вообще" % OLD_VER)

    print("-" * 64)
    if fails:
        print("RESULT: FAIL (%d)" % len(fails))
        for f in fails:
            print("  - %s" % f)
        print("Повторно прогонять apply_c4_p2_v0917.py / apply_ver_v0917.py"
              " НЕ нужно, если FAIL только из-за уже применённых хунков:"
              " они fail-closed (exit 2, файл не тронут). Чинить якорями.")
        return 2
    print("RESULT: PASS — P2 + VER в дереве присутствуют, остатков значения"
          " %s нет" % OLD_VER)
    print("apply_c4_p2_v0917.py / apply_ver_v0917.py прогонять НЕ нужно"
          " (повторный прогон даст FAIL anchor count=0 — это ожидаемо и"
          " безопасно: fail-closed, файл не тронут).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""apply_c4_p2_v0917.py — 0.9.17 P2 (логи): windowed vs console сборка.

HTQ 4f6fe37f (0917_HIVE_PATCHES_C4P3), ЦИКЛ-4 / P2. Зона: hive_client.py.

ТЗ: hive_client.py — `CONSOLE_BUILD = sys.stdout is not None`;
    windowed-сборка (hive_client.exe) файловый лог НЕ создаёт (hive.log нет);
    console-сборка (hive_client_console.exe) — полный hive.log (DEBUG) + консоль.

ФАКТ (file_read 29.12, hive_client.py = 1532 стр.):
    модуля `logging` / `logging.FileHandler` в hive_client.py НЕТ.
    Файловый лог пишет класс SafeLog (прямой append в self.path, ~стр.131-155).
    Поэтому «FileHandler не создаётся» реализовано гейтом SafeLog.file_enabled:
      windowed -> файл не открывается вовсе (hive.log отсутствует);
      console  -> файл + дубль в stdout (print).

Семантика: fail-closed + EOL-aware (эталон v05_dev/apply_crlf_batch_v0917.py):
    bytes -> detect EOL -> LF-норм -> ВСЕ якоря count==1 (ДО записи) ->
    replace -> вернуть EOL -> .tmp -> os.replace.
    count != 1 -> sys.exit(2), файл НЕ тронут.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# --------------------------------------------------------------------------- #
# Якоря (дословно из hive_client.py, проверено file_read 29.12)
# --------------------------------------------------------------------------- #

# H1: определение CONSOLE_BUILD рядом с LOG_FILENAME (стр. ~99-101)
A1 = (
    'UI_DIR = _resolve_ui_dir()\n'
    'HISTORY_FILENAME = "hive_history.json"\n'
    'LOG_FILENAME = "hive.log"\n'
)
R1 = A1 + (
    '\n'
    '# 0.9.17 P2 (логи): windowed-сборка (hive_client.exe, PyInstaller --windowed)\n'
    '# стартует без консоли -> sys.stdout is None. В ней файловый лог НЕ создаём\n'
    '# (hive.log отсутствует — ожидаемое поведение по ТЗ P2). console-сборка\n'
    '# (hive_client_console.exe) пишет полный hive.log (DEBUG) + дублирует в консоль.\n'
    'CONSOLE_BUILD = sys.stdout is not None\n'
)

# H2: SafeLog.__init__ — флаг файлового лога (стр. ~131-133)
A2 = (
    '        self._token = token or ""\n'
    '        self._lock = threading.Lock()\n'
)
R2 = (
    '        self._token = token or ""\n'
    '        self._lock = threading.Lock()\n'
    '        # 0.9.17 P2: файловый лог только в console-сборке (см. CONSOLE_BUILD).\n'
    '        # windowed: hive.log не создаётся вовсе (ТЗ P2).\n'
    '        self.file_enabled = bool(CONSOLE_BUILD)\n'
)

# H3: SafeLog.__call__ — запись в файл под гейтом (стр. ~143-152)
A3 = (
    '        with self._lock:\n'
    '            try:\n'
    '                with open(self.path, "a", encoding="utf-8") as f:\n'
    '                    f.write(line + "\\n")\n'
    '            except OSError:\n'
    '                pass\n'
    '        try:\n'
    '            print(line)\n'
    '        except Exception:\n'
    '            pass\n'
)
R3 = (
    '        # 0.9.17 P2: в windowed-сборке файл не пишем (hive.log не создаётся).\n'
    '        if self.file_enabled:\n'
    '            with self._lock:\n'
    '                try:\n'
    '                    with open(self.path, "a", encoding="utf-8") as f:\n'
    '                        f.write(line + "\\n")\n'
    '                except OSError:\n'
    '                    pass\n'
    '        try:\n'
    '            print(line)\n'
    '        except Exception:\n'
    '            pass\n'
)

HUNKS = [
    ("hive_client.py", A1, R1),
    ("hive_client.py", A2, R2),
    ("hive_client.py", A3, R3),
]


def _detect_eol(raw: bytes) -> str:
    """CRLF, если в первых 4 КБ есть \\r\\n (эталон apply_crlf_batch_v0917.py)."""
    return "\r\n" if b"\r\n" in raw[:4096] else "\n"


def _read_lf(path):
    """-> (текст в LF, eol файла)."""
    with open(path, "rb") as f:
        raw = f.read()
    eol = _detect_eol(raw)
    text = raw.decode("utf-8")
    if eol == "\r\n":
        text = text.replace("\r\n", "\n")
    return text, eol


def main():
    root = DEFAULT_ROOT

    # --- проход 1: fail-closed — ВСЕ якоря проверяются ДО любой записи ---
    files = {}
    for rel, anchor, _repl in HUNKS:
        p = os.path.join(root, rel)
        if p not in files:
            if not os.path.isfile(p):
                print("FAIL нет файла: %s" % p)
                return 2
            files[p] = _read_lf(p)
        text, _eol = files[p]
        n = text.count(anchor)
        if n != 1:
            print("FAIL anchor count=%d (ожидалось 1) в %s\n--- якорь ---\n%s\n---"
                  % (n, rel, anchor))
            return 2

    # --- проход 2: применяем хунки ---
    applied = {}
    for rel, anchor, repl in HUNKS:
        p = os.path.join(root, rel)
        text, eol = files[p]
        files[p] = (text.replace(anchor, repl, 1), eol)
        applied[p] = applied.get(p, 0) + 1

    # --- проход 3: возврат EOL -> .tmp -> os.replace ---
    for p, (text, eol) in files.items():
        out = text.replace("\n", eol) if eol == "\r\n" else text
        tmp = p + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out.encode("utf-8"))
        os.replace(tmp, p)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (os.path.relpath(p, root), applied[p],
                 "CRLF" if eol == "\r\n" else "LF"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

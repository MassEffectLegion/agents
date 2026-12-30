# -*- coding: utf-8 -*-
"""apply_ver_v0917.py — 0.9.17 VER: APP_VERSION 0.9.16 -> 0.9.17 (якорями).

HTQ 4f6fe37f (0917_HIVE_PATCHES_C4P3), ЦИКЛ-4 / VER. Зона: hive_client.py,
api_core.py, hive_agent/config.py, ui/**.

ПРИНЦИП: НЕ слепой глобальный replace. Меняется ТОЛЬКО литерал значения
версии — длинный хвост исторических комментариев после него сохраняется.

Якорь (проверено file_read 29.12, hive_client.py:51):
    APP_VERSION = "0.9.16"  # 0.9.15.1 (5ed01204): P0-2 DPAPI at-rest + ...
    ^^^^^^^^^^^^^^^^^^^^^^ — меняем только это, хвост остаётся как есть.

ДОПОЛНИТЕЛЬНО (fail-closed, до записи): скан всех файлов зоны на остальные
вхождения "0.9.16". Если найдено ЕЩЁ ОДНО значение версии (шаблон
`version = "0.9.16"` / `APP_VERSION: "0.9.16"`) — sys.exit(2) БЕЗ записи:
значит якорь надо добавить руками. Исторические комментарии ("0.9.16 P1-FIX-5",
"0.9.16 P6 (5d949f34)") — допустимы, печатаются в отчёт как INFO.

EOL-aware (эталон v05_dev/apply_crlf_batch_v0917.py):
    bytes -> detect EOL -> LF-норм -> ВСЕ якоря count==1 (ДО записи) ->
    replace -> вернуть EOL -> .tmp -> os.replace.
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

OLD_VER = "0.9.16"
NEW_VER = "0.9.17"

# --- якоря: (файл, anchor, repl) ------------------------------------------ #
HUNKS = [
    ("hive_client.py",
     'APP_VERSION = "0.9.16"',
     'APP_VERSION = "0.9.17"'),
]

# --- файлы зоны для скана-отчёта (существование не обязательно) ----------- #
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

# «это значение версии, а не исторический комментарий»
VER_VALUE_RE = re.compile(
    r'(?i)(?:app_)?version\s*[=:]\s*["\']' + re.escape(OLD_VER) + r'["\']')


def _detect_eol(raw: bytes) -> str:
    return "\r\n" if b"\r\n" in raw[:4096] else "\n"


def _read_lf(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = _detect_eol(raw)
    text = raw.decode("utf-8")
    if eol == "\r\n":
        text = text.replace("\r\n", "\n")
    return text, eol


def _scan_zone(root):
    """-> (suspicious, info). suspicious = [(rel, lineno, line)] — ещё одно
    ЗНАЧЕНИЕ версии; info = [(rel, lineno, line)] — исторические упоминания."""
    suspicious, info = [], []
    for rel in ZONE_FILES:
        p = os.path.join(root, rel)
        if not os.path.isfile(p):
            continue
        try:
            text, _eol = _read_lf(p)
        except Exception as e:  # noqa: BLE001
            print("WARN не читается %s: %s" % (rel, e))
            continue
        for i, line in enumerate(text.split("\n"), 1):
            if OLD_VER not in line:
                continue
            if VER_VALUE_RE.search(line):
                suspicious.append((rel, i, line.strip()[:160]))
            else:
                info.append((rel, i, line.strip()[:160]))
    return suspicious, info


def main():
    root = DEFAULT_ROOT

    # --- проход 1: fail-closed — якоря ДО любой записи --------------------- #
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

    # --- проход 1b: скан зоны на ДРУГИЕ значения версии ------------------- #
    suspicious, info = _scan_zone(root)
    # сам якорь (hive_client.py:51) в suspicious попадает — исключаем его
    suspicious = [s for s in suspicious
                  if not (s[0] == "hive_client.py"
                          and s[2].startswith('APP_VERSION = "0.9.16"'))]
    if suspicious:
        print("FAIL найдено ещё одно ЗНАЧЕНИЕ версии %s — добавь якорь в HUNKS:"
              % OLD_VER)
        for rel, ln, line in suspicious:
            print("  %s:%d  %s" % (rel, ln, line))
        return 2

    # --- проход 2: применяем хунки ---------------------------------------- #
    applied = {}
    for rel, anchor, repl in HUNKS:
        p = os.path.join(root, rel)
        text, eol = files[p]
        files[p] = (text.replace(anchor, repl, 1), eol)
        applied[p] = applied.get(p, 0) + 1

    # --- проход 3: возврат EOL -> .tmp -> os.replace ---------------------- #
    for p, (text, eol) in files.items():
        out = text.replace("\n", eol) if eol == "\r\n" else text
        tmp = p + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out.encode("utf-8"))
        os.replace(tmp, p)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (os.path.relpath(p, root), applied[p],
                 "CRLF" if eol == "\r\n" else "LF"))

    # --- отчёт по скану --------------------------------------------------- #
    print("-" * 60)
    print("СКАН ЗОНЫ на остатки %s (исторические упоминания — НЕ патчим):" % OLD_VER)
    if not info:
        print("  вхождений %s в файлах зоны БОЛЬШЕ НЕТ" % OLD_VER)
    for rel, ln, line in info:
        print("  INFO %s:%d  %s" % (rel, ln, line))
    print("-" * 60)
    print("VER: APP_VERSION %s -> %s" % (OLD_VER, NEW_VER))
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""test_console_build_v0917.py — тест P2 (логи windowed/console), 0.9.17.

Проверяет ОБЕ ветки, эмулируя сборку через sys.stdout:
  * windowed (hive_client.exe): sys.stdout = None -> CONSOLE_BUILD False ->
    SafeLog файл НЕ создаёт (hive.log отсутствует) — ожидаемое поведение ТЗ P2;
  * console (hive_client_console.exe): sys.stdout = StringIO -> CONSOLE_BUILD True ->
    SafeLog пишет файл (DEBUG) И дублирует строку в консоль.

Запуск: python v05_dev\\test_console_build_v0917.py   (exit 0 = PASS)
Ничего не пишет в рабочее дерево: логи только во временный каталог.
"""
from __future__ import annotations

import importlib.util
import io
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CLIENT = os.path.join(ROOT, "hive_client.py")

FAILS = []


def check(name, cond, detail=""):
    print("  [%s] %-28s %s" % ("OK" if cond else "FAIL", name, detail))
    if not cond:
        FAILS.append(name)


def _load(modname, stdout_obj):
    """Импортировать hive_client.py заново при подменённом sys.stdout."""
    old = sys.stdout
    sys.stdout = stdout_obj
    try:
        spec = importlib.util.spec_from_file_location(modname, CLIENT)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[modname] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.stdout = old


def main():
    if not os.path.isfile(CLIENT):
        print("FAIL нет файла %s" % CLIENT)
        return 2
    tmp = tempfile.mkdtemp(prefix="hive_p2_")
    try:
        # ---------- 1. windowed-сборка: sys.stdout is None ---------- #
        print("1) windowed (sys.stdout=None)")
        mod_w = _load("hive_client_p2_windowed", None)
        check("CONSOLE_BUILD=False", mod_w.CONSOLE_BUILD is False,
              "CONSOLE_BUILD=%r" % (mod_w.CONSOLE_BUILD,))
        p_w = os.path.join(tmp, "hive_windowed.log")
        log_w = mod_w.SafeLog(path=p_w, token="sk-test-token-123")
        log_w("windowed: строка не должна попасть в файл", "DEBUG")
        log_w("windowed: вторая строка", "INFO")
        check("hive.log НЕ создан", not os.path.exists(p_w),
              "exists=%s" % os.path.exists(p_w))
        check("file_enabled=False", getattr(log_w, "file_enabled", None) is False,
              "file_enabled=%r" % (getattr(log_w, "file_enabled", None),))

        # ---------- 2. console-сборка: sys.stdout = StringIO ---------- #
        print("2) console (sys.stdout=StringIO)")
        buf = io.StringIO()
        mod_c = _load("hive_client_p2_console", buf)
        check("CONSOLE_BUILD=True", mod_c.CONSOLE_BUILD is True,
              "CONSOLE_BUILD=%r" % (mod_c.CONSOLE_BUILD,))
        p_c = os.path.join(tmp, "hive_console.log")
        log_c = mod_c.SafeLog(path=p_c, token="sk-test-token-123")
        check("file_enabled=True", getattr(log_c, "file_enabled", None) is True,
              "file_enabled=%r" % (getattr(log_c, "file_enabled", None),))
        old = sys.stdout
        sys.stdout = buf
        try:
            log_c("console: DEBUG-строка", "DEBUG")
            log_c("console: токен sk-test-token-123 не должен утечь", "INFO")
        finally:
            sys.stdout = old
        check("hive.log создан", os.path.exists(p_c), "path=%s" % p_c)
        body = ""
        if os.path.exists(p_c):
            with open(p_c, "r", encoding="utf-8") as f:
                body = f.read()
        check("DEBUG в файле", "[DEBUG] console: DEBUG-строка" in body,
              "len=%d" % len(body))
        check("токен замаскирован", "sk-test-token-123" not in body
              and "sk-****" in body, "mask_ok")
        check("дубль в консоль", "console: DEBUG-строка" in buf.getvalue(),
              "stdout_len=%d" % len(buf.getvalue()))

        # ---------- 3. статическая проверка исходника ---------- #
        print("3) исходник hive_client.py")
        with open(CLIENT, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
        check("CONSOLE_BUILD определён", "CONSOLE_BUILD = sys.stdout is not None" in src)
        check("гейт в SafeLog.__call__", "if self.file_enabled:" in src)
        check("флаг в SafeLog.__init__", "self.file_enabled = bool(CONSOLE_BUILD)" in src)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("-" * 60)
    if FAILS:
        print("ИТОГ: FAIL (%d): %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("ИТОГ: PASS (все проверки P2)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

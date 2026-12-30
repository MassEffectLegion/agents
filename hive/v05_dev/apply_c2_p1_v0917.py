# -*- coding: utf-8 -*-
"""apply_c2_p1_v0917.py — 0.9.17 P1 (ЦИКЛ-2, key_dsf4): слой app_settings в config.py.

Что делает: config.load_config() после чтения config.json спрашивает
settings_store.effective_config() — если БД есть и app_settings не пуст, возвращает
настройки ИЗ БД (источник правды). Нет БД / не мигрировано / слой упал -> как раньше
(config.json) — нулевая регрессия для longlive/RAG/MCP/workers/yaml-skills.

Новый файл hive_agent/settings_store.py кладётся отдельно (не этим скриптом).

Правило R-A (fail-closed): якорь = дословная цитата; src.count(anchor)==1 иначе
sys.exit(2) БЕЗ записи; ВСЕ якоря проверяются ДО записи; .tmp -> os.replace;
EOL файла определяется по bytes и восстанавливается (config.py = LF).
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

ANCHOR = (
    'def load_config(path: str) -> dict:\n'
    '    """Прочитать config.json. Отсутствие файла -> {} (инструменты вернут «конфиг не задан»)."""\n'
    '    if not path or not os.path.isfile(path):\n'
    '        return {}\n'
    '    with open(path, "r", encoding="utf-8") as f:\n'
    '        return json.load(f)\n'
)

REPL = (
    'def load_config(path: str) -> dict:\n'
    '    """Прочитать config.json. Отсутствие файла -> {} (инструменты вернут «конфиг не задан»).\n'
    '\n'
    '    0.9.17 P1 (замечание человека №1): после однократной миграции ИСТОЧНИК ПРАВДЫ —\n'
    '    таблица app_settings (SQLite, hive_agent/settings_store.py). config.json остаётся\n'
    '    DUMP-ом для отката и НЕ читается. БД нет / app_settings пуст / слой упал ->\n'
    '    читаем config.json как раньше (нулевая регрессия для longlive, RAG, MCP,\n'
    '    workers, yaml-skills).\n'
    '    """\n'
    '    if not path or not os.path.isfile(path):\n'
    '        return {}\n'
    '    with open(path, "r", encoding="utf-8") as f:\n'
    '        data = json.load(f)\n'
    '    try:\n'
    '        from . import settings_store as _ss\n'
    '        _eff = _ss.effective_config(path, data)\n'
    '        if _eff:\n'
    '            return _eff\n'
    '    except Exception:  # noqa: BLE001 — слой настроек НЕ должен ломать загрузку конфига\n'
    '        pass\n'
    '    return data\n'
)

HUNKS = [(os.path.join("hive_agent", "config.py"), ANCHOR, REPL)]


def _read(path):
    """(text_lf, eol_bytes) — EOL определяется по первым байтам файла."""
    with open(path, "rb") as f:
        raw = f.read()
    eol = b"\r\n" if raw[:400].count(b"\r\n") > 0 else b"\n"
    text = raw.decode("utf-8")
    if eol == b"\r\n":
        text = text.replace("\r\n", "\n")
    return text, eol


def _write(path, text, eol):
    data = text.encode("utf-8")
    if eol == b"\r\n":
        data = data.replace(b"\n", b"\r\n")
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ROOT
    # --- 1) ВСЕ якоря проверяются ДО любой записи (fail-closed) ---
    plan = []
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % path)
            sys.exit(2)
        text, eol = _read(path)
        n = text.count(anchor)
        if n != 1:
            print("FAIL якорь %s: count=%d (ожидалось 1) — запись НЕ выполнена" % (rel, n))
            sys.exit(2)
        if repl.strip() and text.count(repl) >= 1:
            print("SKIP %s: замена уже применена" % rel)
            continue
        plan.append((rel, path, text, eol, anchor, repl))
    if not plan:
        print("OK ничего не применено (всё уже на месте)")
        return
    # --- 2) запись ---
    for rel, path, text, eol, anchor, repl in plan:
        new = text.replace(anchor, repl, 1)
        _write(path, new, eol)
        print("OK %s 1 hunk(s) applied (EOL=%s)" % (rel, "CRLF" if eol == b"\r\n" else "LF"))


if __name__ == "__main__":
    main()

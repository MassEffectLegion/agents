# -*- coding: utf-8 -*-
"""
hive_agent/control_plane.py — разделение control-plane и data-plane (0.9.15.1, P0-3).

Зачем
-----
Агент имеет доступ к sqlite-инструментам (sqlite_query / sqlite_execute /
sqlite_import_csv / sqlite_export_csv). Часть таблиц — это УПРАВЛЯЮЩИЙ СЛОЙ
самого клиента (сессии, журнал вызовов инструментов, аудит). Агент не должен
ни читать, ни писать их: иначе он может подделать журнал, скрыть свои действия
или переписать историю сессий.

Что запрещено (DENYLIST)
------------------------
* таблицы: sessions, tool_events, agent_audit;
* «сырые» виртуальные таблицы sqlite (обход страничного доступа):
  sqlite_dbpage, sqlite_dbdata, sqlite_dbptr;
* PRAGMA writable_schema (позволяет переписать схему в обход DDL).

Как проверяется
---------------
SQL разбирается собственным токенайзером (stdlib, без sqlite3-парсера):
  * комментарии -- и /* */ пропускаются;
  * строковые литералы ('...', X'...') НЕ считаются именами таблиц;
  * идентификаторы в кавычках ("...", `...`, [...]) и без кавычек
    нормализуются (снимаются кавычки, "" -> ");
  * любое совпадение имени с denylist (в любой позиции: FROM, INTO, UPDATE,
    JOIN, ON, PRAGMA, CREATE/ALTER/DROP/REINDEX/ANALYZE, CTE) -> ЗАПРЕТ.

FAIL-CLOSED
-----------
Если SQL не удалось разобрать (незакрытая кавычка/комментарий, вложенные
конструкции, которые токенайзер не понимает) — доступ ЗАПРЕЩАЕТСЯ.
Ложное срабатывание (например, колонка с именем `sessions`) — осознанная
плата за fail-closed: агент получит понятную ошибку и переформулирует запрос.

Публичный API
-------------
    check_sql(sql) -> (ok: bool, reason: str)
    denied_tables_in(sql) -> list[str]
    CONTROL_PLANE_TABLES, CONTROL_PLANE_ERROR
"""

from __future__ import annotations

__all__ = [
    "CONTROL_PLANE_TABLES", "CONTROL_PLANE_ERROR",
    "check_sql", "denied_tables_in", "is_control_plane_table",
]

# Таблицы управляющего слоя клиента (агент — НЕ читает и НЕ пишет).
CONTROL_PLANE_TABLES = ("sessions", "tool_events", "agent_audit")

# Обходные пути: сырые страницы sqlite и перезапись схемы.
_CONTROL_PLANE_EXTRA = (
    "sqlite_dbpage", "sqlite_dbdata", "sqlite_dbptr", "writable_schema",
)

_DENY = frozenset(t.lower() for t in CONTROL_PLANE_TABLES + _CONTROL_PLANE_EXTRA)

CONTROL_PLANE_ERROR = "control-plane table: read/write by agent forbidden"


class _ParseError(Exception):
    """SQL не разобран -> fail-closed."""


def is_control_plane_table(name) -> bool:
    """True, если имя (в любой раскладке/кавычках) — таблица control-plane."""
    if name is None:
        return False
    s = str(name).strip().strip('"`[]').lower()
    return s in _DENY


# --------------------------------------------------------------------------- #
# Токенайзер
# --------------------------------------------------------------------------- #

_IDENT_EXTRA = "_$"


def _tokenize(sql: str):
    """Разобрать SQL на токены. Вернуть список (kind, value).

    kind: 'ident' (имя/слово, кавычки сняты), 'string' (литерал), 'punct'.
    Бросает _ParseError при незакрытой кавычке/комментарии.
    """
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]

        # -- комментарий до конца строки
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            continue

        # -- блочный комментарий
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            if j < 0:
                raise _ParseError("незакрытый блочный комментарий")
            i = j + 2
            continue

        # -- строковый литерал '...' ('' = экранированная кавычка)
        if ch == "'":
            j = i + 1
            while True:
                k = sql.find("'", j)
                if k < 0:
                    raise _ParseError("незакрытый строковый литерал")
                if k + 1 < n and sql[k + 1] == "'":
                    j = k + 2
                    continue
                i = k + 1
                break
            out.append(("string", ""))
            continue

        # -- blob-литерал X'...'
        if ch in "xX" and i + 1 < n and sql[i + 1] == "'":
            j = sql.find("'", i + 2)
            if j < 0:
                raise _ParseError("незакрытый blob-литерал")
            i = j + 1
            out.append(("string", ""))
            continue

        # -- идентификатор в двойных кавычках ("a""b" -> a"b)
        if ch == '"':
            buf = []
            j = i + 1
            while True:
                k = sql.find('"', j)
                if k < 0:
                    raise _ParseError("незакрытый идентификатор в кавычках")
                buf.append(sql[j:k])
                if k + 1 < n and sql[k + 1] == '"':
                    buf.append('"')
                    j = k + 2
                    continue
                i = k + 1
                break
            out.append(("ident", "".join(buf)))
            continue

        # -- идентификатор в обратных кавычках
        if ch == "`":
            buf = []
            j = i + 1
            while True:
                k = sql.find("`", j)
                if k < 0:
                    raise _ParseError("незакрытый идентификатор в `кавычках`")
                buf.append(sql[j:k])
                if k + 1 < n and sql[k + 1] == "`":
                    buf.append("`")
                    j = k + 2
                    continue
                i = k + 1
                break
            out.append(("ident", "".join(buf)))
            continue

        # -- идентификатор в [скобках]
        if ch == "[":
            k = sql.find("]", i + 1)
            if k < 0:
                raise _ParseError("незакрытый идентификатор в [скобках]")
            out.append(("ident", sql[i + 1:k]))
            i = k + 1
            continue

        # -- обычное слово/имя
        if ch.isalnum() or ch in _IDENT_EXTRA or ord(ch) > 127:
            j = i
            while j < n and (sql[j].isalnum() or sql[j] in _IDENT_EXTRA
                             or ord(sql[j]) > 127):
                j += 1
            out.append(("ident", sql[i:j]))
            i = j
            continue

        # -- прочая пунктуация
        out.append(("punct", ch))
        i += 1
    return out


# --------------------------------------------------------------------------- #
# Публичная проверка
# --------------------------------------------------------------------------- #

def denied_tables_in(sql):
    """Список запрещённых имён, найденных в SQL (пустой список = чисто).

    Бросает _ParseError, если SQL не разобран (вызывающий -> fail-closed).
    """
    found = []
    for kind, val in _tokenize(sql or ""):
        if kind != "ident":
            continue
        low = val.strip().lower()
        if low in _DENY and low not in found:
            found.append(low)
    return found


def check_sql(sql):
    """Проверить SQL на обращение к control-plane.

    Возврат: (True, "") — можно выполнять;
             (False, reason) — запрещено (fail-closed при неразборе).
    """
    if not sql or not str(sql).strip():
        return True, ""
    try:
        found = denied_tables_in(sql)
    except _ParseError as e:
        return False, ("%s (fail-closed: SQL не разобран — %s)"
                       % (CONTROL_PLANE_ERROR, e))
    except Exception as e:  # noqa: BLE001
        return False, ("%s (fail-closed: %s)" % (CONTROL_PLANE_ERROR,
                                                 type(e).__name__))
    if found:
        return False, "%s (%s)" % (CONTROL_PLANE_ERROR, ", ".join(found))
    return True, ""


# --------------------------------------------------------------------------- #
# Мини-selftest (python -m hive_agent.control_plane)
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    must_deny = [
        "SELECT * FROM sessions",
        'SELECT * FROM "sessions"',
        "SELECT * FROM `sessions`",
        "SELECT * FROM [sessions]",
        "SELECT * FROM main.sessions",
        'SELECT * FROM "main"."sessions"',
        "INSERT INTO sessions(id) VALUES (1)",
        "UPDATE tool_events SET x=1",
        "DELETE FROM agent_audit",
        "SELECT * FROM agent_audit -- comment",
        "SELECT * FROM /* c */ sessions",
        "PRAGMA table_info(sessions)",
        "PRAGMA writable_schema=ON",
        "SELECT * FROM sqlite_dbpage",
        "WITH sessions AS (SELECT 1) SELECT * FROM sessions",
        "CREATE TABLE sessions(a)",
        "DROP TABLE agent_audit",
        "SELECT * FROM sessions WHERE 1=1",
        "SELECT * FROM \"sess\"\"ions\" , sessions",
        "SELECT * FROM sessions WHERE x='unterminated",   # fail-closed
        "SELECT * FROM t /* unterminated",                # fail-closed
    ]
    must_allow = [
        "SELECT * FROM tasks",
        "SELECT * FROM sessions_backup",
        "SELECT 'sessions' AS label FROM tasks",
        "SELECT * FROM tasks WHERE note = 'agent_audit'",
        "INSERT INTO tasks(id, title) VALUES (1, 'sessions')",
        "SELECT * FROM \"my sessions\"",
        "UPDATE tasks SET status='done' WHERE id=1",
        "SELECT count(*) FROM tool_events_archive",
    ]
    for s in must_deny:
        okk, why = check_sql(s)
        assert not okk, "ДОЛЖНО быть запрещено: %s" % s
    for s in must_allow:
        okk, why = check_sql(s)
        assert okk, "ДОЛЖНО быть разрешено: %s (%s)" % (s, why)
    print("control_plane selftest OK: deny=%d allow=%d"
          % (len(must_deny), len(must_allow)))

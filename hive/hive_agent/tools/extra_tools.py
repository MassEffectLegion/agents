# -*- coding: utf-8 -*-
"""extra_tools.py — v0.4.4 (646a286d): инструменты из самоотчёта агента (E:\\tmp\\hive.txt).

Группы:
  * sqlite_*   — работа с локальной sqlite (в т.ч. с БД самого агента: self-диагностика);
  * file_move/copy/delete/checksum — то, чего не хватало в плагине «Файлы»;
  * rag_stats / rag_ingest_dir — батч-инжест каталога за один вызов + состояние базы;
  * env_list   — имена переменных среды из конфига (значения не показываются).

Границы ИБ (сверено с path_guard.py):
  * любой путь проходит PathGuard: вне workdirs = DENIED; внутри workdir по-прежнему
    закрыты config.json, hive.db*, *.key/*.pem/*token*/*password* — то есть
    «агент читает свой конфиг с паролями» остаётся невозможным;
  * БД агента лежит РЯДОМ С EXE (вне workdirs): доступ к ней возможен только через
    agent.sqlite_self_access (по умолчанию true, выключается человеком) либо явный
    agent.sqlite_allow=[...]. Это осознанный компромисс: без него «агент чинит себя
    сам» недостижимо, при этом секреты он по-прежнему не видит;
  * write-операции (sqlite_execute, sqlite_import_csv, file_move, file_delete)
    проходят общий confirm-гейт цикла (agent_loop -> extra_tools.WRITE_TOOLS);
  * sqlite_execute делает авто-бэкап VACUUM INTO и работает в транзакции (откат при
    ошибке); read-путь открыт mode=ro + PRAGMA query_only — писать туда нельзя физически;
  * ATTACH/load_extension/readfile запрещены, несколько операторов за вызов запрещены,
    SELECT без LIMIT обрезается по лимиту строк.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from pathlib import Path

from ._common import err, get_cfg, get_guard, ok

__all__ = [
    "sqlite_list", "sqlite_schema", "sqlite_query", "sqlite_execute", "sqlite_backup",
    "sqlite_import_csv", "sqlite_export_csv",
    "file_move", "file_copy", "file_delete", "file_checksum",
    "rag_stats", "rag_ingest_dir", "env_list",
    "WRITE_TOOLS",
]

# инструменты, требующие подтверждения человека (подключается в agent_loop)
WRITE_TOOLS = {"sqlite_execute", "sqlite_import_csv", "file_move", "file_delete"}

_MAX_ROWS_DEFAULT = 200
_MAX_ROWS_HARD = 2000
_FORBIDDEN_SQL = ("attach", "detach", "load_extension", "readfile", "writefile",
                  "edit(", "eval(")

# 0.9.15.1 (P0-3, ревью qwen4-max): control-plane separation — таблицы
# sessions / tool_events / agent_audit агенту недоступны ни на чтение, ни на
# запись (см. hive_agent/control_plane.py). Импорт fail-closed: если модуль
# недоступен, sqlite-инструменты отказывают (см. _sql_guard).
try:
    from ..control_plane import (check_sql as _cp_check_sql,
                                 is_control_plane_table as _cp_is_table)
except Exception:  # noqa: BLE001
    try:
        from hive_agent.control_plane import (check_sql as _cp_check_sql,
                                              is_control_plane_table as _cp_is_table)
    except Exception:  # noqa: BLE001
        _cp_check_sql = None

        def _cp_is_table(name):
            return False


# ---------------------------------------------------------------- helpers -- #
def _resolve(ctx, path):
    g = get_guard(ctx)
    return g.resolve(str(path))


def _sqlite_denied_reason(ctx, path: Path):
    """Путь к sqlite разрешён, если: (а) он внутри workdirs и не в чёрном списке
    PathGuard, либо (б) явно разрешён человеком (agent.sqlite_allow) или это база
    самого агента при agent.sqlite_self_access=true."""
    cfg = get_cfg(ctx) or {}
    agent = getattr(cfg, "agent", None) or {}
    if not isinstance(agent, dict):
        agent = {}
    low = str(path).lower()
    for pat in (agent.get("sqlite_deny") or []):
        if str(pat).lower() in low:
            return "запрещено агент.sqlite_deny: %s" % pat
    for pat in (agent.get("sqlite_allow") or []):
        s = str(pat).strip().lower()
        if s and (s == low or s in low):
            return None
    if getattr(cfg, "sqlite_self_access", True):
        base = ""
        try:
            base = os.path.realpath(str(getattr(cfg, "db_path", "")
                                        or "hive.db")).lower()
        except Exception:  # noqa: BLE001
            base = ""
        if base and os.path.realpath(low) == base:
            return None
        if os.path.basename(low).startswith("hive.db"):
            # exe может сидеть в read-only каталоге -> база уезжает в %APPDATA%
            return None
    g = get_guard(ctx)
    if g.is_allowed(path):
        return None
    return ("путь к sqlite вне разрешённых каталогов. Варианты: положить .db в рабочий "
            "каталог агента либо добавить путь в agent.sqlite_allow (config.json, "
            "правит только человек)")


def _connect(path: Path, read_only: bool):
    """read_only -> file:...?mode=ro + PRAGMA query_only (двойная страховка)."""
    if read_only:
        uri = "file:%s?mode=ro" % str(path).replace("\\", "/")
        con = sqlite3.connect(uri, uri=True, timeout=10)
        con.execute("PRAGMA query_only=ON;")
    else:
        con = sqlite3.connect(str(path), timeout=15)
    con.row_factory = sqlite3.Row
    return con


def _clamp_rows(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return _MAX_ROWS_DEFAULT
    return max(1, min(_MAX_ROWS_HARD, n))


def _sql_guard(sql: str):
    s = (sql or "").strip()
    if not s:
        return None, "пустой SQL"
    low = s.lower()
    for word in _FORBIDDEN_SQL:
        if word in low:
            return None, "запрещено: %s" % word
    if ";" in s.rstrip(";"):
        return None, "один запрос за вызов (точка с запятой внутри запрещена)"
    # 0.9.15.1 (P0-3): control-plane таблицы — запрет + fail-closed при неразборе.
    if _cp_check_sql is None:
        return None, ("control-plane guard unavailable: sqlite-инструменты "
                      "заблокированы (fail-closed)")
    _cp_ok, _cp_why = _cp_check_sql(s)
    if not _cp_ok:
        return None, _cp_why
    return s, None


def _csv_read(path: Path, delim, limit: int):
    import csv
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        sniff = f.read(4096)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sniff, delimiters=delim or ",;\t|")
            d = dialect.delimiter
        except Exception:  # noqa: BLE001
            d = delim or ","
        rdr = csv.reader(f, delimiter=d)
        header, rows = None, []
        for row in rdr:
            if header is None:
                header = row
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
    return header, rows



# ------------------------------------------------------------ sqlite_* ---- #
def sqlite_list(ctx, args: dict | None = None) -> str:
    """Найти .db/.sqlite в рабочих каталогах (размер, mtime, наличие WAL)."""
    args = args or {}
    cfg = get_cfg(ctx) or {}
    roots = args.get("roots") or (getattr(cfg, "workdirs", None) or [])
    out, scanned = [], 0
    exts = (".db", ".sqlite", ".sqlite3", ".db3")
    for r in (roots or []):
        try:
            base = _resolve(ctx, r)
        except Exception as e:  # noqa: BLE001
            continue
        for dp, dn, fn in os.walk(str(base)):
            dn[:] = [d for d in dn if d not in (".git", "__pycache__", "node_modules")]
            for f in fn:
                scanned += 1
                if not f.lower().endswith(exts):
                    continue
                p = Path(dp) / f
                try:
                    st = p.stat()
                except OSError:
                    continue
                _reason = _sqlite_denied_reason(ctx, p)
                out.append({"path": str(p), "size": st.st_size,
                            "mtime": int(st.st_mtime),
                            "wal": (p.parent / (f + "-wal")).exists(),
                            "readonly_ok": os.access(str(p), os.R_OK),
                            "allowed": _reason is None,
                            # 0.9.14 п.Б: причина denied/allowed — человек видит расхождение
                            "reason": ("разрешено" if _reason is None else _reason)})
                if len(out) >= int(args.get("limit", 200) or 200):
                    return ok(databases=out, files_scanned=scanned, truncated=True)
    return ok(databases=out, files_scanned=scanned, truncated=False,
              message=("allowed=true значит путь можно передавать в sqlite_*; "
                       "иначе нужен agent.sqlite_allow (правит человек)"))


def sqlite_schema(ctx, args: dict | None = None) -> str:
    """DDL таблиц, индексы, FK + 3 sample-строки (read-only)."""
    args = args or {}
    if not args.get("path"):
        return err("нужен path (файл sqlite)")
    try:
        p = _resolve(ctx, args["path"])
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    if not p.is_file():
        return err("файл не найден: %s" % p)
    why = _sqlite_denied_reason(ctx, p)
    if why:
        return err(why)
    like = args.get("like")
    max_tables = int(args.get("max_tables", 30) or 30)
    try:
        con = _connect(p, True)
    except sqlite3.Error as e:
        return err("не удалось открыть (только чтение): %s" % e)
    try:
        tables = [r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        # 0.9.15.1 (P0-3): control-plane таблицы агенту не показываем и не
        # сэмплируем (иначе sqlite_schema = обходной канал чтения).
        tables = [t for t in tables if not _cp_is_table(t)]
        if like:
            tables = [t for t in tables if like.lower() in t.lower()]
        out = []
        for t in tables[:max_tables]:
            q = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                            (t,)).fetchone()
            cols = [dict(c) for c in con.execute("PRAGMA table_info(%s)" % _ident(t)).fetchall()]
            idx = [dict(r) for r in con.execute("PRAGMA index_list(%s)" % _ident(t)).fetchall()]
            fks = [dict(r) for r in con.execute("PRAGMA foreign_key_list(%s)" % _ident(t)).fetchall()]
            try:
                n = con.execute("SELECT COUNT(*) c FROM %s" % _ident(t)).fetchone()["c"]
            except sqlite3.Error:
                n = -1
            item = {"table": t, "rows": n, "ddl": (q["sql"] if q else ""),
                    "columns": cols, "indexes": idx}
            if fks:
                item["foreign_keys"] = fks
            if args.get("samples", True):
                try:
                    item["sample"] = [dict(r) for r in con.execute(
                        "SELECT * FROM %s LIMIT 3" % _ident(t)).fetchall()]
                except sqlite3.Error:
                    item["sample"] = []
            out.append(item)
        version = None
        try:
            version = con.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error:
            pass
        return ok(path=str(p), tables_total=len(tables), tables=out,
                  truncated=len(tables) > max_tables, user_version=version,
                  fts_enabled=any("fts" in (t or "").lower() for t in tables))
    finally:
        con.close()


def _ident(name: str) -> str:
    """Экранирование имени таблицы/колонки (у нас нет SQL-конструктора)."""
    s = str(name).replace('"', '""')
    if not s or any(ch in s for ch in "\x00\n\r"):
        raise sqlite3.OperationalError("некорректное имя объекта")
    return '"%s"' % s


def sqlite_query(ctx, args: dict | None = None) -> str:
    """read-only SELECT (mode=ro + query_only, лимит строк, таймаут, ATTACH закрыт)."""
    args = args or {}
    if not args.get("path"):
        return err("нужен path")
    sql, why = _sql_guard(args.get("sql") or args.get("query") or "")
    if why:
        return err(why)
    if not sql.lower().lstrip().startswith(("select", "with", "pragma table_info",
                                            "pragma index_list", "explain")):
        return err("sqlite_query умеет только SELECT/WITH/EXPLAIN/PRAGMA(read); "
                   "для записи — sqlite_execute (с подтверждением)")
    try:
        p = _resolve(ctx, args["path"])
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    if not p.is_file():
        return err("файл не найден: %s" % p)
    why2 = _sqlite_denied_reason(ctx, p)
    if why2:
        return err(why2)
    limit = _clamp_rows(args.get("limit", _MAX_ROWS_DEFAULT))
    if not any(k in sql.lower() for k in ("limit", "count(")):
        sql_probe = sql
    else:
        sql_probe = None
    try:
        con = _connect(p, True)
        con.set_progress_handler(lambda: 1 if _aborted(ctx) else 0, 20000)
    except sqlite3.Error as e:
        return err("отказ открытия: %s" % e)
    try:
        cur = con.execute(sql, tuple(args.get("params") or ()))
        rows = cur.fetchmany(limit + 1)
        truncated = len(rows) > limit
        rows = rows[:limit]
        cols = [d[0] for d in (cur.description or [])]
        data = [_shrink(dict(zip(cols, tuple(r)))) for r in rows]
        res = {"path": str(p), "columns": cols, "rows": data, "count": len(data),
               "truncated": truncated, "read_only": True}
        if sql_probe and truncated:
            res["hint"] = "добавь LIMIT или агрегат — выборка обрезана"
        return ok(**res)
    except sqlite3.Error as e:
        return err("sqlite_query: %s" % e)
    finally:
        con.close()


_ABORT = {"until": 0.0}


def _aborted(ctx) -> bool:
    stop = (ctx or {}).get("stop")
    return bool(stop and getattr(stop, "is_set", lambda: False)())


def _shrink(row: dict, maxlen: int = 400) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, (bytes, bytearray, memoryview)):
            out[k] = "<bytes len=%d>" % len(v)
        elif isinstance(v, str) and len(v) > maxlen:
            out[k] = v[:maxlen] + "…"
        else:
            out[k] = v
    return out


def sqlite_execute(ctx, args: dict | None = None) -> str:
    """write c подтверждением: авто-бэкап VACUUM INTO, одна операция в транзакции."""
    args = args or {}
    if not args.get("path"):
        return err("нужен path")
    sql, why = _sql_guard(args.get("sql") or "")
    if why:
        return err(why)
    first = sql.lower().lstrip().split(None, 1)[0]
    if first in ("select", "with", "explain"):
        return err("для чтения используй sqlite_query")
    try:
        p = _resolve(ctx, args["path"])
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    if not p.is_file():
        return err("файл не найден: %s" % p)
    why2 = _sqlite_denied_reason(ctx, p)
    if why2:
        return err(why2)
    if args.get("dry_run"):
        return ok(dry_run=True, will_execute=sql[:500], path=str(p),
                  note="изменений не было; повтори без dry_run, чтобы применить")
    backup = None
    if args.get("backup", True):
        # VACUUM INTO = ЗАПИСЬ снапшота в новый файл: через mode=ro это невозможно
        # («attempt to write a readonly database»), поэтому соединение обычное, но
        # никаких изменений исходной базы тут не делается (только чтение + снапшот).
        con = None
        try:
            con = sqlite3.connect(str(p), timeout=15)
            stamp = _stamp()
            backup = p.parent / ("%s.bak_%s.sqlite" % (p.stem, stamp))
            n = 1
            while backup.exists():          # VACUUM INTO не перезаписывает файл
                backup = p.parent / ("%s.bak_%s_%d.sqlite" % (p.stem, stamp, n))
                n += 1
            con.execute("VACUUM INTO ?", (str(backup),))
        except sqlite3.Error as e:
            try:
                if backup and backup.exists():
                    backup.unlink()
            except OSError:
                pass
            return err("бэкап не выполнен, изменение ОТМЕНЕНО: %s" % e)
        finally:
            if con is not None:
                con.close()
    try:
        con = sqlite3.connect(str(p), timeout=15, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(sql, tuple(args.get("params") or ()))
            changed = cur.rowcount
            con.execute("COMMIT")
        except sqlite3.Error:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
        return ok(path=str(p), affected=changed, statement=sql[:300],
                  backup=str(backup) if backup else None,
                  note="откат: подмени файл из backup (sqlite_backup покажет список)")
    except sqlite3.Error as e:
        return err("sqlite_execute: %s (данные не изменены, бэкап=%s)"
                   % (e, backup if backup else "не требовался"))


def _stamp() -> str:
    """Метка имени бэкапа. Микросекунды обязательны: VACUUM INTO ОТКАЗЫВАЕТСЯ
    писать в существующий файл, поэтому две операции в одну секунду (например,
    пакет из двух sqlite_execute в одном шаге) иначе сорвались бы на этапе бэкапа."""
    import time
    t = time.time()
    return "%s_%06d" % (time.strftime("%Y%m%d_%H%M%S", time.localtime(t)),
                        int((t % 1) * 1000000))


def sqlite_backup(ctx, args: dict | None = None) -> str:
    """VACUUM INTO в указанный/соседний файл; без path — список существующих бэкапов."""
    args = args or {}
    if not args.get("path"):
        return err("нужен path")
    try:
        p = _resolve(ctx, args["path"])
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    if not p.is_file():
        return err("файл не найден: %s" % p)
    why = _sqlite_denied_reason(ctx, p)
    if why:
        return err(why)
    if args.get("list"):
        baks = sorted([f.name for f in p.parent.glob(p.stem + ".bak_*.sqlite")])
        return ok(path=str(p), backups=baks[-30:], count=len(baks))
    dest = args.get("dest")
    if dest:
        try:
            d = _resolve(ctx, dest)
        except Exception as e:  # noqa: BLE001
            return err("dest отклонён: %s" % e)
    else:
        d = p.parent / ("%s.backup_%s.sqlite" % (p.stem, _stamp()))
        n = 1
        while d.exists():
            d = p.parent / ("%s.backup_%s_%d.sqlite" % (p.stem, _stamp(), n))
            n += 1
    con = None
    try:
        con = sqlite3.connect(str(p), timeout=15)   # VACUUM INTO требует не-ro
        con.execute("VACUUM INTO ?", (str(d),))
        return ok(path=str(p), backup=str(d), size=(d.stat().st_size if d.exists() else None),
                  note="консистентный снапшот без остановки работы (VACUUM INTO)")
    except sqlite3.Error as e:
        return err("sqlite_backup: %s" % e)
    finally:
        if con is not None:
            con.close()


def sqlite_import_csv(ctx, args: dict | None = None) -> str:
    """Импорт CSV в таблицу (write, под подтверждением). created_table если её не было."""
    args = args or {}
    for k in ("path", "csv", "table"):
        if not args.get(k):
            return err("нужен %s" % k)
    try:
        p = _resolve(ctx, args["path"])
        cpath = _resolve(ctx, args["csv"])
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    if not p.is_file() or not cpath.is_file():
        return err("файл не найден (db или csv)")
    why = _sqlite_denied_reason(ctx, p)
    if why:
        return err(why)
    table = str(args["table"])
    # 0.9.15.1 (P0-3): запись в control-plane таблицу запрещена.
    if _cp_check_sql is None:
        return err("control-plane guard unavailable (fail-closed)")
    _cp_ok, _cp_why = _cp_check_sql("INSERT INTO %s" % table)
    if not _cp_ok:
        return err(_cp_why)
    header, rows = _csv_read(cpath, args.get("delimiter"),
                             _clamp_rows(args.get("limit", 5000)))
    if not header:
        return err("CSV пуст (нет заголовка)")
    cols = [str(h).strip() or ("col%d" % i) for i, h in enumerate(header)]
    created = False
    try:
        con = sqlite3.connect(str(p), timeout=15, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            have = {r[1] for r in con.execute("PRAGMA table_info(%s)" % _ident(table))}
            if not have:
                coldefs = ", ".join("%s TEXT" % _ident(c) for c in cols)
                con.execute("CREATE TABLE %s (%s)" % (_ident(table), coldefs))
                created = True
                have = set(cols)
                missing = []
            else:
                missing = [c for c in cols if c not in have]
                if missing and args.get("add_columns", False):
                    for c in missing:
                        con.execute("ALTER TABLE %s ADD COLUMN %s TEXT"
                                    % (_ident(table), _ident(c)))
                    have |= set(missing)
                    missing = []
                elif missing:
                    raise sqlite3.OperationalError(
                        "в таблице нет колонок %s (добавь add_columns=true)" % missing)
            placeholders = ",".join("?" * len(cols))
            sqlins = "INSERT INTO %s (%s) VALUES (%s)" % (
                _ident(table), ",".join(_ident(c) for c in cols), placeholders)
            n = 0
            for r in rows:
                vals = [(r[i] if i < len(r) else None) for i in range(len(cols))]
                con.execute(sqlins, tuple(vals))
                n += 1
            con.execute("COMMIT")
        except sqlite3.Error:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
        return ok(table=table, inserted=n, columns=cols, created_table=created,
                  source=str(cpath))
    except sqlite3.Error as e:
        return err("sqlite_import_csv: %s (транзакция откачена)" % e)


def sqlite_export_csv(ctx, args: dict | None = None) -> str:
    """Экспорт запроса/таблицы в CSV (read-only источник, запись в workdir)."""
    args = args or {}
    if not args.get("path"):
        return err("нужен path (sqlite)")
    sql = args.get("sql") or ""
    table = args.get("table")
    if not sql and not table:
        return err("нужен sql или table")
    if sql:
        s, why = _sql_guard(sql)
        if why:
            return err(why)
        if not s.lower().lstrip().startswith(("select", "with")):
            return err("только SELECT")
        sql = s
    else:
        sql = "SELECT * FROM %s" % _ident(str(table))
        # 0.9.15.1 (P0-3): экспорт control-plane таблицы запрещён.
        if _cp_check_sql is None:
            return err("control-plane guard unavailable (fail-closed)")
        _cp_ok, _cp_why = _cp_check_sql(sql)
        if not _cp_ok:
            return err(_cp_why)
    try:
        p = _resolve(ctx, args["path"])
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    why2 = _sqlite_denied_reason(ctx, p)
    if why2:
        return err(why2)
    out_arg = args.get("out") or ("%s_export_%s.csv" % (
        (table or "query").strip()[:24].replace(" ", "_"), _stamp()))
    try:
        dest = _resolve(ctx, out_arg)
    except Exception as e:  # noqa: BLE001
        return err("путь вывода отклонён: %s" % e)
    limit = _clamp_rows(args.get("limit", 2000))
    try:
        con = _connect(p, True)
        cur = con.execute(sql, tuple(args.get("params") or ()))
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(limit + 1)
        truncated = len(rows) > limit
        rows = rows[:limit]
        con.close()
        import csv as _csv
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8-sig", newline="") as f:
            w = _csv.writer(f)
            w.writerow(cols)
            for r in rows:
                w.writerow(["" if v is None else v for v in tuple(r)])
        return ok(out=str(dest), rows=len(rows), columns=cols, truncated=truncated)
    except sqlite3.Error as e:
        return err("sqlite_export_csv: %s" % e)
    except OSError as e:
        return err("запись csv: %s" % e)


# ------------------------------------------------------- файловые утилиты -- #
def file_move(ctx, args: dict | None = None) -> str:
    """Переместить/переименовать файл внутри рабочих каталогов (write, подтверждение)."""
    return _file_op(ctx, args, move=True)


def file_copy(ctx, args: dict | None = None) -> str:
    return _file_op(ctx, args, move=False)


def _file_op(ctx, args, move: bool):
    args = args or {}
    src, dst = args.get("src") or args.get("path"), args.get("dst")
    if not src or not dst:
        return err("нужны src и dst")
    verb = "перемещение" if move else "копирование"
    try:
        s = _resolve(ctx, src)
        d = _resolve(ctx, dst)
    except Exception as e:  # noqa: BLE001
        return err("%s отклонено: %s" % (verb, e))
    if not s.is_file():
        return err("источник не найден: %s" % s)
    if d.exists() and not args.get("overwrite"):
        return err("приемник существует: %s (передай overwrite=true, если заменить)" % d)
    if d == s:
        return err("src и dst совпадают")
    try:
        d.parent.mkdir(parents=True, exist_ok=True)
        if move:
            shutil.move(str(s), str(d))
        else:
            shutil.copy2(str(s), str(d))
        return ok(action="move" if move else "copy", src=str(s), dst=str(d),
                  size=(d.stat().st_size if d.exists() else None))
    except (OSError, shutil.Error) as e:
        return err("%s: %s" % (verb, e))


def file_delete(ctx, args: dict | None = None) -> str:
    """Удалить файл в рабочий каталог агента (write, подтверждение). Карантин: archive/."""
    args = args or {}
    path = args.get("path")
    if not path:
        return err("нужен path")
    try:
        p = _resolve(ctx, path)
    except Exception as e:  # noqa: BLE001
        return err("удаление отклонено: %s" % e)
    if not p.is_file():
        return err("файл не найден: %s" % p)
    if not args.get("purge"):
        try:
            arch = _resolve(ctx, "archive")
            arch.mkdir(parents=True, exist_ok=True)
            dest = arch / ("%s.deleted_%s" % (p.stem, _stamp()))
            shutil.move(str(p), str(dest))
            return ok(action="quarantine", src=str(p), archive=str(dest),
                      note="файл перемещён в archive/, а не удалён (откат возможен); "
                           "полное удаление — purge=true")
        except Exception as e:  # noqa: BLE001
            return err("в карантин не удалось (%s); purge=true удалит без возврата" % e)
    try:
        p.unlink()
        return ok(action="delete", src=str(p), purged=True)
    except OSError as e:
        return err("file_delete: %s" % e)


def file_checksum(ctx, args: dict | None = None) -> str:
    """sha256/md5 файла (для trusted_script_hashes и контроля целостности)."""
    args = args or {}
    path = args.get("path")
    if not path:
        return err("нужен path")
    try:
        p = _resolve(ctx, path)
    except Exception as e:  # noqa: BLE001
        return err("путь отклонён: %s" % e)
    if not p.is_file():
        return err("файл не найден: %s" % p)
    algo = str(args.get("algo") or "sha256").lower()
    if algo not in ("sha256", "md5", "sha1"):
        return err("algo: sha256|md5|sha1")
    try:
        h = hashlib.new(algo)
        size = 0
        with open(p, "rb") as f:
            while True:
                b = f.read(1 << 20)
                if not b:
                    break
                size += len(b)
                h.update(b)
        return ok(path=str(p), algo=algo, digest=h.hexdigest(), size=size,
                  size_mb=round(size / 1048576.0, 2),
                  mtime=int(p.stat().st_mtime))
    except OSError as e:
        return err("file_checksum: %s" % e)


# --------------------------------------------------------------- RAG/память -- #
def rag_stats(ctx, args: dict | None = None) -> str:
    """Состояние RAG: число чанков, настройки, распределение по файлам."""
    store = (ctx or {}).get("store")
    if store is None:
        return err("хранилище недоступно")
    try:
        settings = store.rag_settings()
        n = store.rag_count()
        by_src = []
        try:
            by_src = [dict(r) for r in store.query_all(
                "SELECT source_file, COUNT(*) chunks, SUM(LENGTH(text)) chars "
                "FROM rag_chunks GROUP BY source_file ORDER BY chunks DESC LIMIT 50")]
        except sqlite3.Error:
            pass
        return ok(chunks=n, settings=settings, by_source=by_src,
                  empty=(n == 0),
                  hint=("RAG пуст — попроси человека нажать «Обновить RAG» или "
                        "ингестируй каталог: rag_ingest_dir(dir=...)" if n == 0 else
                        "для точечного поиска — rag_search(query=...)"))
    except Exception as e:  # noqa: BLE001
        return err("rag_stats: %s" % e)


def rag_ingest_dir(ctx, args: dict | None = None) -> str:
    """Батч-инжест каталога за ОДИН вызов (вместо 93 вызовов embed_and_store)."""
    args = args or {}
    if not args.get("dir"):
        return err("нужен dir (каталог с .md/.txt)")
    try:
        base = _resolve(ctx, args["dir"])
    except Exception as e:  # noqa: BLE001
        return err("каталог отклонён: %s" % e)
    if not base.is_dir():
        return err("каталог не найден: %s" % base)
    exts = tuple(str(e).lower() for e in (args.get("exts") or (".md", ".txt")))
    limit_files = int(args.get("max_files", 200) or 200)
    call = (ctx or {}).get("call_tool")
    files = []
    for dp, dn, fn in os.walk(str(base)):
        dn[:] = [d for d in dn if d not in (".git", "__pycache__")]
        for f in sorted(fn):
            if f.lower().endswith(exts):
                files.append(os.path.join(dp, f))
    if not files:
        return ok(dir=str(base), files=[], ingested=0, skipped=0,
                  message="подходящих файлов нет (расширения: %s)" % ", ".join(exts))
    if len(files) > limit_files:
        files = files[:limit_files]
    results, ok_n, skip_n, fail = [], 0, 0, []
    import json as _json
    for f in files:
        a = {"path": f}
        if args.get("reingest"):
            a["reingest"] = True
        try:
            if callable(call):
                raw = call("embed_and_store", a)
            else:
                from .rag_tools import embed_and_store
                raw = embed_and_store(ctx, a)
            r = _json.loads(raw) if isinstance(raw, str) else dict(raw)
        except Exception as e:  # noqa: BLE001
            fail.append({"file": f, "error": str(e)[:160]})
            continue
        if r.get("ok"):
            ins = int(r.get("inserted") or 0)
            skip_n += int(r.get("skipped") or 0)
            if ins:
                ok_n += 1
                results.append({"file": f, "inserted": ins})
            else:
                skip_n += 1
        else:
            fail.append({"file": f, "error": str(r.get("error"))[:160]})
        if (ctx or {}).get("stop") and getattr(ctx["stop"], "is_set", lambda: False)():
            return ok(dir=str(base), ingested=ok_n, skipped=skip_n, files=results,
                      failed=fail, stopped=True, message="остановлено пользователем")
    return ok(dir=str(base), files_total=len(files), ingested=ok_n, skipped=skip_n,
              changed=results, failed=fail[:20],
              note="повторный инжест идемпотентен по sha256 чанка")


def env_list(ctx, args: dict | None = None) -> str:
    """Имена переменных среды из конфига агента (значения — секреты, не показываются)."""
    cfg = get_cfg(ctx) or {}
    env = getattr(cfg, "env", None)
    if env is None and isinstance(cfg, dict):
        env = cfg.get("env") or {}
    return ok(names=sorted((env or {}).keys()), count=len(env or {}),
              note=("значения намеренно не отдаются: они могут быть секретами. "
                    "Скрипты агента видят их через os.environ; проверка связки — "
                    "credential_check/config_selfcheck"))

# -*- coding: utf-8 -*-
"""postgres_tools.py — query_postgres_local, list_postgres_tables, get_table_schema,
bulk_insert_to_postgres. psycopg2 импортируется лениво; без config.postgres — «конфиг не задан»."""
from __future__ import annotations

import base64
import datetime
import decimal
import json
import re
import uuid

from ._common import ToolError, ok, err, clamp, get_cfg

__all__ = ["query_postgres_local", "list_postgres_tables", "get_table_schema",
           "bulk_insert_to_postgres"]

_FORBID = re.compile(r"\b(insert|update|delete|drop|alter|create|truncate|grant|copy|vacuum|attach|call|do)\b", re.I)
_READONLY_OK = re.compile(r"^\s*(select|with|explain)\b", re.I)


def _pg_cfg(ctx):
    cfg = get_cfg(ctx)
    pg = getattr(cfg, "postgres", {}) or {}
    if not pg or not pg.get("host") or not pg.get("db"):
        raise ToolError("конфиг не задан: postgres (host/db/user) — заполните config.json "
                        "или панель агента; можно работать без БД")
    return pg


def _connect(ctx, timeout_sec=30):
    pg = _pg_cfg(ctx)
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        raise ToolError("psycopg2 не установлен (pip install psycopg2-binary) — PG недоступен")
    import psycopg2
    try:
        conn = psycopg2.connect(
            host=pg.get("host"), port=int(pg.get("port", 5432)), dbname=pg.get("db"),
            user=pg.get("user"), password=pg.get("password", ""),
            connect_timeout=5,
            options="-c statement_timeout=%d" % (int(timeout_sec) * 1000),
        )
        sp = pg.get("search_path")
        if sp:
            with conn.cursor() as cur:
                cur.execute("SET search_path TO " + sp)
        return conn
    except Exception as e:
        raise ToolError("Postgres недоступен: host=%s db=%s (%s); проверьте config.postgres/VPN"
                        % (pg.get("host"), pg.get("db"), e))


def _jsonable(v):
    if isinstance(v, (datetime.date, datetime.datetime, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        return {"__bytea__": base64.b64encode(b).decode("ascii"), "bytes": len(b)}
    return v


def query_postgres_local(ctx, sql, allow_write=False, limit=100, timeout_sec=30):
    if not sql or not sql.strip():
        return err("пустой запрос")
    q = sql.strip().rstrip(";")
    if ";" in q:
        return err("один запрос за вызов (без ';' внутри)")
    pg = getattr(get_cfg(ctx), "postgres", {}) or {}
    if not allow_write:
        if not _READONLY_OK.match(q) or _FORBID.search(q):
            return err("разрешены только SELECT/WITH/EXPLAIN")
    else:
        if not pg.get("allow_write"):
            return err("запись запрещена конфигом (postgres.allow_write=false)")
    limit = clamp(limit, 1, 1000, 100)
    try:
        conn = _connect(ctx, timeout_sec)
    except ToolError as e:
        return err(str(e))
    try:
        with conn.cursor() as cur:
            cur.execute(q)
            if cur.description is None:
                conn.commit()
                return ok(columns=[], rowcount=cur.rowcount, truncated=False, rows=[])
            cols = [d[0] for d in cur.description]
            rows = cur.fetchmany(limit)
            truncated = cur.fetchone() is not None
            out = [{c: _jsonable(v) for c, v in zip(cols, r)} for r in rows]
            if allow_write:
                conn.commit()
            return ok(columns=cols, rowcount=len(out), truncated=truncated, rows=out)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        msg = str(e)
        if "does not exist" in msg:
            msg += " — посмотрите list_postgres_tables"
        return err(msg)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def list_postgres_tables(ctx, schemas=None, name_like="%", limit=100):
    pg = getattr(get_cfg(ctx), "postgres", {}) or {}
    if not schemas:
        sp = pg.get("search_path", "agents_main,public")
        schemas = [s.strip() for s in sp.split(",") if s.strip()]
    limit = clamp(limit, 1, 500, 100)
    sql = ("SELECT c.table_schema, c.table_name, t.table_type, "
           "COALESCE(c.reltuples,0)::bigint AS est_rows, "
           "pg_size_pretty(pg_total_relation_size(c.oid)) AS size "
           "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
           "JOIN information_schema.tables t ON t.table_schema=n.nspname AND t.table_name=c.relname "
           "WHERE n.nspname = ANY(%s) AND c.relname LIKE %s "
           "ORDER BY 1,2 LIMIT %s")
    try:
        conn = _connect(ctx)
    except ToolError as e:
        return err(str(e))
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (schemas, name_like, limit))
            rows = cur.fetchall()
        items = [{"schema": r[0], "name": r[1], "type": r[2],
                  "est_rows": int(r[3]), "est_rows_exact": False, "size": r[4]} for r in rows]
        if not items:
            return err("в схемах %s таблиц нет — проверьте schemas" % schemas)
        return ok(schemas=schemas, count=len(items), items=items)
    except Exception as e:
        return err(str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_table_schema(ctx, table, schema="public", sample_rows=3):
    if not table:
        return err("нужна table")
    if "." in table:
        schema, table = table.split(".", 1)
    sample_rows = clamp(sample_rows, 0, 3, 3)
    try:
        conn = _connect(ctx)
    except ToolError as e:
        return err(str(e))
    try:
        from psycopg2 import sql as pgsql
        with conn.cursor() as cur:
            cur.execute("SELECT column_name, data_type, is_nullable, column_default, ordinal_position "
                        "FROM information_schema.columns WHERE table_schema=%s AND table_name=%s "
                        "ORDER BY ordinal_position", (schema, table))
            cols = cur.fetchall()
            if not cols:
                return err("таблица не найдена: %s.%s" % (schema, table))
            columns = [{"name": c[0], "type": c[1], "nullable": c[2] == "YES",
                        "default": c[3], "position": c[4]} for c in cols]
            cur.execute("SELECT kcu.column_name FROM information_schema.table_constraints tc "
                        "JOIN information_schema.key_column_usage kcu ON kcu.constraint_name=tc.constraint_name "
                        "WHERE tc.constraint_type='PRIMARY KEY' AND tc.table_schema=%s AND tc.table_name=%s",
                        (schema, table))
            pk = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname=%s AND tablename=%s",
                        (schema, table))
            indexes = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT kcu.column_name, ccu.table_schema, ccu.table_name, ccu.column_name "
                        "FROM information_schema.table_constraints tc "
                        "JOIN information_schema.key_column_usage kcu ON kcu.constraint_name=tc.constraint_name "
                        "JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name=tc.constraint_name "
                        "WHERE tc.constraint_type='FOREIGN KEY' AND tc.table_schema=%s AND tc.table_name=%s",
                        (schema, table))
            fks = [{"column": r[0], "ref_schema": r[1], "ref_table": r[2], "ref_column": r[3]}
                   for r in cur.fetchall()]
            samples = []
            if sample_rows:
                cur.execute(pgsql.SQL("SELECT * FROM {}.{} LIMIT %s").format(
                    pgsql.Identifier(schema), pgsql.Identifier(table)), (sample_rows,))
                scols = [d[0] for d in cur.description]
                for r in cur.fetchall():
                    row = {}
                    for c, v in zip(scols, r):
                        jv = _jsonable(v)
                        if isinstance(jv, str) and len(jv) > 200:
                            jv = jv[:200] + "…"
                        row[c] = jv
                    samples.append(row)
        return ok(table="%s.%s" % (schema, table), columns=columns, pk=pk,
                  indexes=indexes, fks=fks, samples=samples)
    except Exception as e:
        return err(str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def bulk_insert_to_postgres(ctx, table, rows=None, rows_json=None, batch_size=200, dry_run=False):
    if not table:
        return err("нужна table")
    pg = getattr(get_cfg(ctx), "postgres", {}) or {}
    if not pg.get("allow_write"):
        return err("запись запрещена конфигом (postgres.allow_write=false)")
    if rows_json and not rows:
        try:
            rows = json.loads(rows_json)
        except Exception as e:
            return err("rows_json не JSON: %s" % e)
    if not rows:
        return err("нет строк")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return err("rows должен быть массивом объектов")
    cols = list(rows[0].keys())
    for r in rows:
        if set(r.keys()) != set(cols):
            return err("различающиеся наборы ключей в строках")
    batch_size = clamp(batch_size, 1, 1000, 200)
    schema, tbl = ("public", table)
    if "." in table:
        schema, tbl = table.split(".", 1)
    try:
        conn = _connect(ctx)
    except ToolError as e:
        return err(str(e))
    try:
        from psycopg2 import sql as pgsql
        with conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=%s AND table_name=%s", (schema, tbl))
            known = {r[0] for r in cur.fetchall()}
            if not known:
                return err("таблица не найдена: %s.%s" % (schema, tbl))
            unknown = [c for c in cols if c not in known]
            if unknown:
                return err("нет колонки %s в %s; есть: %s" % (unknown[0], table, sorted(known)))
            if dry_run:
                return ok(table=table, would_insert=len(rows), columns=cols, dry_run=True)
            insert = pgsql.SQL("INSERT INTO {}.{} ({}) VALUES ({})").format(
                pgsql.Identifier(schema), pgsql.Identifier(tbl),
                pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols),
                pgsql.SQL(", ").join(pgsql.Placeholder() for _ in cols))
            inserted = 0
            batches = 0
            for i in range(0, len(rows), batch_size):
                group = rows[i:i + batch_size]
                vals = []
                for r in group:
                    vals.append(tuple(
                        json.dumps(r[c], ensure_ascii=False) if isinstance(r[c], (dict, list)) else r[c]
                        for c in cols))
                cur.executemany(insert, vals)
                conn.commit()
                inserted += len(group)
                batches += 1
        return ok(table=table, inserted=inserted, batches=batches, dry_run=False)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return err(str(e), inserted=0)
    finally:
        try:
            conn.close()
        except Exception:
            pass

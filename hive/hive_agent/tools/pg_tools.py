# -*- coding: utf-8 -*-
"""hive_agent/tools/pg_tools.py — PostgreSQL-инструменты (query_postgres_local,
list_postgres_tables, get_table_schema, bulk_insert_to_postgres).

Без config.postgres -> человекочитаемая ошибка «конфиг не задан».
Read-only по умолчанию; запись только при allow_write=true И config.postgres.allow_write=true.
Секреты (password) только из config, не в аргументах/логах.
"""
from __future__ import annotations

import json
import re

from .helpers import ok, err, clamp

READ_ONLY_RE = re.compile(r"^\s*(SELECT|WITH|EXPLAIN)\b", re.IGNORECASE)
WRITE_RE = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT)\b",
                      re.IGNORECASE)


def _pg_cfg(ctx):
    pg = ctx["cfg"].postgres
    if not pg:
        return None, err("конфиг не задан: заполните секцию postgres в config.json "
                         "(host/port/db/user/password) или используйте db_api_query")
    return pg, None


def _connect(pg, timeout_sec=30):
    import psycopg2
    conn = psycopg2.connect(
        host=pg.get("host"), port=int(pg.get("port", 5432)),
        dbname=pg.get("db", "agents"), user=pg.get("user"),
        password=pg.get("password", ""),
        connect_timeout=int(pg.get("connect_timeout", 10)),
        options=f"-c search_path={','.join(pg.get('schemas', ['agents_main', 'public']))}"
                f" -c statement_timeout={int(timeout_sec) * 1000}")
    conn.autocommit = False
    return conn


def query_postgres_local(ctx, args: dict) -> str:
    pg, e = _pg_cfg(ctx)
    if e:
        return e
    try:
        sql = (args.get("sql") or "").strip().rstrip(";")
        if not sql:
            return err("не задан sql")
        if ";" in sql:
            return err("только ОДИН SQL-запрос, без ';' внутри")
        allow_write = bool(args.get("allow_write", False))
        if not READ_ONLY_RE.match(sql):
            if not (allow_write and pg.get("allow_write")):
                return err("запись запрещена: требуется allow_write=true в аргументах "
                           "И config.postgres.allow_write=true")
        limit = clamp(args.get("limit", 100), 1, 1000, 100)
        timeout_sec = clamp(args.get("timeout_sec", 30), 1, 600, 30)
        conn = _connect(pg, timeout_sec)
        try:
            cur = conn.cursor()
            cur.execute(sql)
            if cur.description:
                cols = [d[0] for d in cur.description]
                rows_raw = cur.fetchmany(limit + 1)
                truncated = len(rows_raw) > limit
                rows = [dict(zip(cols, [str(v) if v is not None else None for v in r]))
                        for r in rows_raw[:limit]]
                conn.commit()
                return ok(columns=cols, rows=rows, rowcount=len(rows),
                          truncated=truncated)
            conn.commit()
            return ok(columns=[], rows=[], rowcount=cur.rowcount, truncated=False)
        finally:
            conn.close()
    except Exception as e:
        return err(f"query_postgres_local: {type(e).__name__}: {e}")


def list_postgres_tables(ctx, args: dict) -> str:
    pg, e = _pg_cfg(ctx)
    if e:
        return e
    try:
        schemas = args.get("schemas") or pg.get("schemas") or ["agents_main", "public"]
        name_like = args.get("name_like", "%")
        limit = clamp(args.get("limit", 100), 1, 500, 100)
        conn = _connect(pg)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT table_schema, table_name, table_type FROM information_schema.tables"
                " WHERE table_schema = ANY(%s) AND table_name LIKE %s"
                " ORDER BY table_schema, table_name LIMIT %s",
                (list(schemas), name_like, limit))
            out = []
            for schema, name, ttype in cur.fetchall():
                cur.execute("SELECT COALESCE(reltuples::bigint,0), "
                            "pg_size_pretty(pg_total_relation_size(%s::regclass))",
                            (f'"{schema}"."{name}"',))
                est, size = cur.fetchone()
                out.append({"schema": schema, "name": name, "type": ttype,
                            "rows_estimate": int(est), "size": size})
            conn.commit()
            return ok(schemas=schemas, count=len(out), tables=out)
        finally:
            conn.close()
    except Exception as e:
        return err(f"list_postgres_tables: {type(e).__name__}: {e}")


def _split_table(table: str) -> tuple[str, str]:
    if "." in table:
        s, t = table.split(".", 1)
        return s, t
    return "public", table


def get_table_schema(ctx, args: dict) -> str:
    pg, e = _pg_cfg(ctx)
    if e:
        return e
    try:
        table = args.get("table") or ""
        if not table or not re.match(r"^[\w.\"']+$", table):
            return err("некорректное имя таблицы")
        schema, name = _split_table(table)
        if args.get("schema"):
            schema = args["schema"]
        sample_rows = clamp(args.get("sample_rows", 3), 0, 3, 3)
        conn = _connect(pg)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT column_name, data_type, is_nullable, column_default"
                " FROM information_schema.columns"
                " WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (schema, name))
            columns = [{"name": c, "type": t, "nullable": n == "YES", "default": d}
                       for c, t, n, d in cur.fetchall()]
            if not columns:
                return err(f"таблица не найдена: {schema}.{name}")
            cur.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname=%s AND tablename=%s",
                (schema, name))
            indexes = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conrelid = (%s || '.' || %s)::regclass", (schema, name))
            fkeys = [{"name": c, "def": d} for c, d in cur.fetchall()]
            samples = []
            if sample_rows:
                cur.execute(f'SELECT * FROM "{schema}"."{name}" LIMIT %s', (sample_rows,))
                cols = [d[0] for d in cur.description]
                samples = [dict(zip(cols, [str(v) if v is not None else None for v in r]))
                           for r in cur.fetchall()]
            conn.commit()
            return ok(table=f"{schema}.{name}", columns=columns,
                      indexes=indexes, foreign_keys=fkeys, sample_rows=samples)
        finally:
            conn.close()
    except Exception as e:
        return err(f"get_table_schema: {type(e).__name__}: {e}")


def bulk_insert_to_postgres(ctx, args: dict) -> str:
    pg, e = _pg_cfg(ctx)
    if e:
        return e
    if not pg.get("allow_write"):
        return err("запись запрещена: установите config.postgres.allow_write=true")
    try:
        table = args.get("table") or ""
        if not table or not re.match(r"^[\w.\"']+$", table):
            return err("некорректное имя таблицы")
        rows = args.get("rows")
        if rows is None and args.get("rows_json"):
            rows = json.loads(args["rows_json"])
        if not rows or not isinstance(rows, list):
            return err("не задан rows (массив объектов) или rows_json")
        batch_size = clamp(args.get("batch_size", 200), 1, 1000, 200)
        dry_run = bool(args.get("dry_run", False))
        schema, name = _split_table(table)
        conn = _connect(pg)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT column_name, data_type FROM information_schema.columns"
                " WHERE table_schema=%s AND table_name=%s", (schema, name))
            valid = {c: t for c, t in cur.fetchall()}
            if not valid:
                return err(f"таблица не найдена: {schema}.{name}")
            keys = list(rows[0].keys())
            bad = [k for k in keys if k not in valid]
            if bad:
                return err(f"неизвестные колонки: {bad}")
            def conv(v, col_type):
                if isinstance(v, (dict, list)):
                    return json.dumps(v, ensure_ascii=False)
                return v
            data = [[conv(r.get(k), valid[k]) for k in keys] for r in rows]
            if dry_run:
                conn.rollback()
                return ok(dry_run=True, table=f"{schema}.{name}",
                          columns=keys, rows_count=len(data))
            placeholders = ",".join(["%s"] * len(keys))
            cur.executemany(
                f'INSERT INTO "{schema}"."{name}" ({",".join(keys)}) VALUES ({placeholders})',
                data)
            conn.commit()
            return ok(table=f"{schema}.{name}", inserted=len(data),
                      batch_size=batch_size)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as e:
        return err(f"bulk_insert_to_postgres: {type(e).__name__}: {e}")

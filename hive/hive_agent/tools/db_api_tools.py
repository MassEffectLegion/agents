# -*- coding: utf-8 -*-
"""hive_agent/tools/db_api_tools.py — db_api_query / db_api_health / db_api_write.

HTTP API db_service (config.db_api_url). Без секции -> «конфиг не задан: db_api».
Read-only на стороне клиента: только SELECT/WITH/EXPLAIN.
"""
from __future__ import annotations

import json
import re

import requests

from .helpers import ok, err, clamp

READ_ONLY_RE = re.compile(r"^\s*(SELECT|WITH|EXPLAIN)\b", re.IGNORECASE)


def _api_url(ctx):
    url = ctx["cfg"].db_api_url
    if not url:
        return None, err("конфиг не задан: db_api — укажите db_api_url в config.json "
                         "(например http://192.0.2.88:8888)")
    return url.rstrip("/"), None


def db_api_query(ctx, args: dict) -> str:
    base, e = _api_url(ctx)
    if e:
        return e
    try:
        query = (args.get("query") or "").strip().rstrip(";")
        if not query:
            return err("не задан query")
        if not READ_ONLY_RE.match(query):
            return err("db_api_query: только read-only SQL (SELECT/WITH/EXPLAIN)")
        if ";" in query:
            return err("только ОДИН запрос, без ';' внутри")
        max_rows = clamp(args.get("max_rows", 100), 1, 1000, 100)
        r = requests.post(base + "/query",
                          json={"query": query, "max_rows": max_rows}, timeout=60)
        r.raise_for_status()
        data = r.json()
        return ok(**data) if isinstance(data, dict) else ok(result=data)
    except requests.exceptions.RequestException as ex:
        return err(f"db_api_query: API недоступен ({ex.__class__.__name__}): {ex}")
    except Exception as ex:
        return err(f"db_api_query: {type(ex).__name__}: {ex}")


def db_api_health(ctx, args: dict) -> str:
    base, e = _api_url(ctx)
    if e:
        return e
    try:
        out = {}
        for ep in ("/health", "/self_stats"):
            try:
                r = requests.get(base + ep, timeout=15)
                out[ep] = r.json() if r.ok else {"status_code": r.status_code}
            except Exception as ex:
                out[ep] = {"error": f"{ex.__class__.__name__}: {ex}"}
        return ok(api_base=base, **out)
    except Exception as ex:
        return err(f"db_api_health: {type(ex).__name__}: {ex}")


def db_api_write(ctx, args: dict) -> str:
    base, e = _api_url(ctx)
    if e:
        return e
    try:
        operation = args.get("operation")
        if operation == "insert":
            table = args.get("table") or ""
            columns = args.get("columns") or []
            rows = args.get("rows") or []
            if not table or not columns or not rows:
                return err("для insert нужны table, columns, rows")
            r = requests.post(base + "/insert",
                              json={"table": table, "columns": columns, "rows": rows},
                              timeout=60)
            r.raise_for_status()
            return ok(operation="insert", **r.json())
        elif operation == "human_request":
            agent_task = args.get("agent_task") or ""
            agent_quest = args.get("agent_quest") or ""
            if not agent_task or not agent_quest:
                return err("для human_request нужны agent_task и agent_quest")
            payload = {"agent_task": agent_task, "agent_quest": agent_quest,
                       "status": args.get("status", "wait")}
            if args.get("task_id"):
                payload["task_id"] = args["task_id"]
            r = requests.post(base + "/human_request", json=payload, timeout=60)
            r.raise_for_status()
            return ok(operation="human_request", **r.json())
        return err(f"неизвестная operation: {operation} (ожидается insert|human_request)")
    except requests.exceptions.RequestException as ex:
        return err(f"db_api_write: API недоступен ({ex.__class__.__name__}): {ex}")
    except Exception as ex:
        return err(f"db_api_write: {type(ex).__name__}: {ex}")

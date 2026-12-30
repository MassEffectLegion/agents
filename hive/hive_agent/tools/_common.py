# -*- coding: utf-8 -*-
"""_common.py — общие помощники инструментов hive_agent."""
from __future__ import annotations

import json
import os

__all__ = ["ToolError", "ok", "err", "dumps", "clamp", "get_cfg", "get_guard",
           "get_store", "get_api", "log_dir", "truncate"]


class ToolError(Exception):
    """Человекочитаемая ошибка инструмента (не трейсбек)."""


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def ok(**kw) -> str:
    d = {"ok": True}
    d.update(kw)
    return dumps(d)


def err(message: str, **kw) -> str:
    d = {"ok": False, "error": str(message)}
    d.update(kw)
    return dumps(d)


def clamp(v, lo, hi, default=None):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default if default is not None else lo
    return max(lo, min(hi, v))


def truncate(text: str, limit: int) -> tuple:
    """(text, truncated)."""
    if text is None:
        return "", False
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def get_cfg(ctx):
    return ctx.get("cfg")


def get_guard(ctx):
    from ..path_guard import PathGuard
    cfg = ctx.get("cfg")
    guard = ctx.get("guard")
    if guard is None:
        # 0.9.14 п.Б: служебная hive.db — allow_self_db (совпадает с sqlite_self_access)
        guard = PathGuard(
            getattr(cfg, "workdirs", []) or [],
            allow_self_db=bool(getattr(cfg, "sqlite_self_access", True)
                               and getattr(cfg, "allow_self_db", True)),
            self_db_real=getattr(cfg, "db_path", None),
        )
        ctx["guard"] = guard
    return guard


def get_store(ctx):
    return ctx.get("store")


def get_api(ctx):
    return ctx.get("api")


def log_dir(ctx) -> str:
    cfg = ctx.get("cfg")
    d = getattr(cfg, "log_dir", "logs") or "logs"
    workdirs = getattr(cfg, "workdirs", []) or []
    if workdirs:
        d = os.path.join(workdirs[0], d)
    os.makedirs(d, exist_ok=True)
    return d

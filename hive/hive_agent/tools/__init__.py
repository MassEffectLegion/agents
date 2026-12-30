# -*- coding: utf-8 -*-
"""tools/__init__.py — реестр инструментов hive_agent.

registry() -> (schemas, {name: callable})
call(name, ctx, args) -> str  (JSON; НИКОГДА не бросает наружу)
Канон: f4469eda_s2v2_tools.md §0.1.

Контракт вызова: fn(ctx: dict, args: dict) -> str(JSON).
Это соответствует agent_loop.py (вызов callables[name](ctx, args))
и всем модулям tools (rag_tools, db_api_tools, ssh_tools, batch_tools, notes_tools).
Файловые модули (file_tools, run_python, postgres_tools) принимают args как kwargs
через обёртку _kwargs_wrapper ниже.
"""
from __future__ import annotations

import json
import os
import threading

from . import _common
from ._common import ToolError, dumps, err

# файловые (kwargs-стиль)
from . import file_tools
from . import run_python
from . import postgres_tools
# dict-args-стиль
from . import db_api_tools
from . import rag_tools
from . import ssh_tools
from . import batch_tools
from . import notes_tools
# v0.3.2 (f89fbdcb): REST-интеграции (http_request/api_dry_run/jira/zabbix/itcrm)
from . import http_tools
from . import http_api_tools
# v0.3.6 (4820cd03): P0-3 самодиагностика конфига
from . import selfcheck_tool
# v0.3.7 (4820cd03, Пакет A): запрос значения у человека (2FA без доступа к экрану)
from . import await_human_tool
# v0.4.1 (9686f513, P0-3): Confluence — чтение/заполнение техдокументации
from . import confluence_tools
# v0.4.2 (9686f513): подключаемые библиотеки (GO человека 15.12, HR dd699a5e)
from . import plugin_selfcheck_tool
# v0.4.4 (646a286d): безопасная настройка доступов (креды не проходят через контекст)
from . import creds_tools
# v0.4.4 (646a286d): sqlite/файловые/RAG-инструменты из самоотчёта агента
from . import extra_tools
# v0.5.2 (1f2e9eab s6): финализация задачи (замечание F человека)
from . import finalize_tool
# 0.9.17 P9(a): отчёт/вопрос человеку через human_request (report_to_human)
from . import report_tools
from ..plugins import loader as _plugin_loader

__all__ = ["registry", "call", "openai_schemas", "TOOL_NAMES"]

_SCHEMAS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools.json")


def _kwargs_wrapper(fn):
    """Обёртка: превращает fn(ctx, **kwargs) в fn(ctx, args: dict)."""
    def wrapper(ctx, args):
        return fn(ctx, **(args or {}))
    return wrapper


_CALLABLES = {
    # файловые (kwargs-стиль -> обёртка)
    "read_local_file_chunked": _kwargs_wrapper(file_tools.read_local_file_chunked),
    "write_local_file": _kwargs_wrapper(file_tools.write_local_file),
    "list_files_in_directory": _kwargs_wrapper(file_tools.list_files_in_directory),
    "run_python_script": _kwargs_wrapper(run_python.run_python_script),
    "query_postgres_local": _kwargs_wrapper(postgres_tools.query_postgres_local),
    "list_postgres_tables": _kwargs_wrapper(postgres_tools.list_postgres_tables),
    "get_table_schema": _kwargs_wrapper(postgres_tools.get_table_schema),
    "bulk_insert_to_postgres": _kwargs_wrapper(postgres_tools.bulk_insert_to_postgres),
    # dict-args-стиль (напрямую)
    "db_api_query": db_api_tools.db_api_query,
    "db_api_health": db_api_tools.db_api_health,
    "db_api_write": db_api_tools.db_api_write,
    "rag_search": rag_tools.rag_search,
    "embed_and_store": rag_tools.embed_and_store,
    "execute_ssh_command": ssh_tools.execute_ssh_command,
    "execute_ssh_command_home": ssh_tools.execute_ssh_command_home,
    "ssh_execute_on_all_servers": ssh_tools.ssh_execute_on_all_servers,
    "download_file_from_server": ssh_tools.download_file_from_server,
    "upload_file_to_server": ssh_tools.upload_file_to_server,
    "batch_file_analyzer": batch_tools.batch_file_analyzer,
    "log_chunk_analyzer": batch_tools.log_chunk_analyzer,
    "save_note": notes_tools.save_note,
    # v0.3.2 (f89fbdcb): 9 инструментов REST-интеграций (dict-args-стиль)
    "http_request": http_api_tools.http_request,
    "api_dry_run": http_api_tools.api_dry_run,
    "jira_search": http_api_tools.jira_search,
    "jira_get": http_api_tools.jira_get,
    "jira_create": http_api_tools.jira_create,
    "jira_transition": http_api_tools.jira_transition,
    "jira_comment": http_api_tools.jira_comment,
    "zabbix_api": http_api_tools.zabbix_api,
    "itcrm_request": http_api_tools.itcrm_request,
    # 0.9.18 P-INT (HTQ a2b42ef8): произвольные интеграции из app_settings
    "integration_call": http_api_tools.integration_call,
    # v0.3.6 (4820cd03): P0-3 — маскированная самодиагностика конфига
    "config_selfcheck": selfcheck_tool.config_selfcheck,
    # v0.3.7 (4820cd03, Пакет A): честный запрос значения у человека
    "await_human": await_human_tool.await_human,
    # v0.4.1 (9686f513, P0-3): 6 инструментов Confluence (search/get read;
    # create/update/attach/labels — write, проходят confirm-гейт)
    "confluence_search": confluence_tools.confluence_search,
    "confluence_get": confluence_tools.confluence_get,
    "confluence_create": confluence_tools.confluence_create,
    "confluence_update": confluence_tools.confluence_update,
    "confluence_attach": confluence_tools.confluence_attach,
    "confluence_labels": confluence_tools.confluence_labels,
    # v0.4.2 (9686f513): диагностика подключаемых библиотек
    "plugin_selfcheck": plugin_selfcheck_tool.plugin_selfcheck,
    # v0.4.4 (646a286d): доступы/креды — статус, безопасная запись, живая проверка
    "credential_status": creds_tools.credential_status,
    "credential_setup": creds_tools.credential_setup,
    "credential_check": creds_tools.credential_check,
    # v0.4.4 (646a286d): 14 инструментов MVP (sqlite/файлы/RAG/env)
    "sqlite_list": extra_tools.sqlite_list,
    "sqlite_schema": extra_tools.sqlite_schema,
    "sqlite_query": extra_tools.sqlite_query,
    "sqlite_execute": extra_tools.sqlite_execute,
    "sqlite_backup": extra_tools.sqlite_backup,
    "sqlite_import_csv": extra_tools.sqlite_import_csv,
    "sqlite_export_csv": extra_tools.sqlite_export_csv,
    "file_move": extra_tools.file_move,
    "file_copy": extra_tools.file_copy,
    "file_delete": extra_tools.file_delete,
    "file_checksum": extra_tools.file_checksum,
    "rag_stats": extra_tools.rag_stats,
    "rag_ingest_dir": extra_tools.rag_ingest_dir,
    "env_list": extra_tools.env_list,
    # v0.5.2 (1f2e9eab s6): «сделал -> финализировал -> цикл закончился»
    "finish_task": finalize_tool.finish_task,
    # 0.9.17 P9(a): отчёт/вопрос человеку (human_request; kind report->info, RISK-1)
    "report_to_human": report_tools.report_to_human,
}

TOOL_NAMES = list(_CALLABLES.keys())
# 0.9.3 (47aa6c4c, A2 п.3): MCP-инструменты — ДИНАМИЧЕСКИЕ (появляются после
# tools/list сервера), поэтому в статический TOOL_NAMES не входят.
# Рантайм-имена: mcp_tool_names(cfg). Схемы MCP в tools.json НЕ пишутся.


def _mcp_pair(cfg):
    """0.9.3 (47aa6c4c): (schemas, callables) MCP-инструментов из mcp_bridge.
    Нет пакета/моста/серверов -> ([], {}) — поведение 0.9.2 (нулевая регрессия)."""
    try:
        from ..mcp import bridge as _mcp_bridge
        return _mcp_bridge.tools_pair(cfg)
    except Exception:  # noqa: BLE001
        return ([], {})


def mcp_tool_names(cfg=None):
    """Имена MCP-инструментов (mcp:<server>/<tool>); [] если MCP выключен."""
    try:
        return list(_mcp_pair(cfg)[1].keys())
    except Exception:  # noqa: BLE001
        return []


def _load_schemas():
    with open(_SCHEMAS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def openai_schemas(cfg=None):
    """Схемы ядра + схем подключённых плагинов (без дублей имён).

    cfg — AgentConfig или dict: нужен только секции plugins. Если cfg не
    передан — плагины не подключаем (обратная совместимость вызовов).
    """
    schemas = _load_schemas()
    if cfg is None:
        return schemas
    extra, _ = _plugin_tools(cfg)
    if extra:
        have = {((s or {}).get("function") or {}).get("name") for s in schemas}
        schemas = schemas + [s for s in extra
                            if ((s or {}).get("function") or {}).get("name") not in have]
    # 0.9.3 (47aa6c4c, A2 п.3): рантайм-мерж MCP-схем (в tools.json НЕ пишутся)
    _mcp_schemas, _ = _mcp_pair(cfg)
    if _mcp_schemas:
        have = {((s or {}).get("function") or {}).get("name") for s in schemas}
        schemas = schemas + [s for s in _mcp_schemas
                             if ((s or {}).get("function") or {}).get("name") not in have]
    return schemas


_PLUGIN_MEMO = {"key": None, "pair": ([], {})}
_PLUGIN_LOCK = threading.RLock()


def _plugin_tools(cfg):
    """Плагины: (schemas, callables). Кэш по id(cfg): UI и цикл агента видят один
    и тот же набор; reload делается через plugin_selfcheck(reload=true)."""
    key = id(cfg)
    with _PLUGIN_LOCK:
        if _PLUGIN_MEMO["key"] != key:
            try:
                _PLUGIN_MEMO["pair"] = _plugin_loader.plugin_tools(cfg)
            except Exception:
                _PLUGIN_MEMO["pair"] = ([], {})
            _PLUGIN_MEMO["key"] = key
        return _PLUGIN_MEMO["pair"]


def reload_plugins(cfg):
    """Перечитать каталоги плагинов (положили файл, не перезапуская exe)."""
    with _PLUGIN_LOCK:
        try:
            st = _plugin_loader.reload_plugins(cfg)
        finally:
            _PLUGIN_MEMO["key"] = None
    return st


def registry(cfg=None):
    """(schemas, {name: callable}) — ядро + подключаемые библиотеки.

    cfg не передан -> только ядро (старое поведение). Конфликт имён: ядро главнее.
    """
    schemas = openai_schemas(cfg)
    callables = dict(_CALLABLES)
    if cfg is not None:
        _, extra_call = _plugin_tools(cfg)
        for name, fn in extra_call.items():
            callables.setdefault(name, fn)
        # 0.9.3 (47aa6c4c, A2 п.3): прокси MCP-инструментов (call() НЕ меняется)
        _, _mcp_call = _mcp_pair(cfg)
        for name, fn in _mcp_call.items():
            callables.setdefault(name, fn)
    return schemas, callables


def call(name: str, ctx: dict, args: dict | None = None) -> str:
    """Единственная точка входа. Возвращает JSON-строку, не бросает наружу.

    v0.4.2 (9686f513): если инструмента нет в ядре, ищем его среди подключённых
    библиотек (ctx['cfg'] -> plugins). Так selftest и прямые вызовы видят то же
    множество инструментов, что и цикл агента.
    """
    fn = _CALLABLES.get(name)
    if fn is None:
        try:
            _s, _c = _plugin_tools((ctx or {}).get("cfg"))
            fn = _c.get(name)
        except Exception:
            fn = None
    if fn is None:
        return err("неизвестный инструмент: %s" % name)
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return err("аргументы должны быть объектом JSON")
    try:
        return fn(ctx, args)
    except ToolError as e:
        return err(str(e))
    except TypeError as e:
        return err("неверные аргументы: %s" % e)
    except Exception as e:  # noqa: BLE001
        log = ctx.get("log")
        if log:
            try:
                log.exception("tool %s failed", name)
            except Exception:
                pass
        return err("%s: %s" % (type(e).__name__, e))

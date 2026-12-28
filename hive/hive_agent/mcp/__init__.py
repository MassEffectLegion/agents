# -*- coding: utf-8 -*-
"""hive_agent.mcp — MCP-мост (mcp_bridge) для hive Client 0.9.0 (P0).

Задача 47aa6c4c-MCPIMPL (HTQ 92a75c99). Спека: 47aa6c4c_mcp_spec/final.md §3
+ senior_review_alfa.md (A1-A7).

ПУБЛИЧНЫЙ API (для патчей key_dsf4):
    from hive_agent.mcp import (init_bridge, get_bridge, tools_schemas,
                                call_mcp_tool, is_mcp_tool, parse_mcp_name,
                                stop_all, statuses)
    from hive_agent.mcp.bridge import McpBridge
    from hive_agent.mcp.config import McpConfig, ServerSpec, mask_text, mask_obj

Точки вставки (см. recon_qlm53.md):
  * tools/__init__.py: openai_schemas() += tools_schemas(cfg);
    registry() += callables() (прокси); call() — БЕЗ ИЗМЕНЕНИЙ (мерж до вызова).
  * agent_loop.py: гейт `name.startswith("mcp:")` -> needs_confirm ВСЕГДА;
    _confirm_decide для mcp:* НЕ применять (A4); payload += server, tool.
  * agent_api.py: agent_settings() += statuses(); confirm TTL -> deny.
  * api_core.py: DEFAULT_CONFIG += "mcp": {"servers": []}; EXTRA_CONFIG_KEYS += "mcp".

Пакет САМОДОСТАТОЧЕН (только stdlib) — selftest работает на голом пакете.
"""
from __future__ import annotations

from .bridge import (McpBridge, call_mcp_tool, get_bridge, init_bridge,
                     is_mcp_tool, parse_mcp_name, restart, set_enabled,
                     servers_view, statuses, stop_all, tools_pair,
                     tools_schemas)
from .config import (McpConfig, ServerSpec, build_child_env, mask_obj,
                     mask_text, tool_allowed, validate_server_spec)
from .registry import McpRegistry, McpToolProxy, make_tool_name

__all__ = [
    "McpBridge", "McpConfig", "ServerSpec", "McpRegistry", "McpToolProxy",
    "init_bridge", "get_bridge", "tools_schemas", "call_mcp_tool",
    "is_mcp_tool", "parse_mcp_name", "stop_all", "statuses",
    "mask_text", "mask_obj", "build_child_env", "tool_allowed",
    "validate_server_spec", "make_tool_name",
    "tools_pair", "servers_view", "restart", "set_enabled",
]

__version__ = "0.9.0"

# -*- coding: utf-8 -*-
"""hive_agent — LLM-агент с инструментами для GUI-клиента hive (S3).

Пакет НЕ интегрируется в hive_client.py (это S4). Публичный API:
  from hive_agent import AgentLoop, AgentConfig, Store, tools
"""
from .config import AgentConfig
from .store import Store
from .agent_loop import AgentLoop, UsageAccumulator, StopRequested, ToolError, SYSTEM_PROMPT
from . import tools

__all__ = ["AgentConfig", "Store", "AgentLoop", "UsageAccumulator",
           "StopRequested", "ToolError", "SYSTEM_PROMPT", "tools"]

# -*- coding: utf-8 -*-
"""hive_agent.plugins — подключаемые библиотеки (см. loader.py).

В ПАПКЕ ЭТОГО КАТАЛОГА лежат только загрузчик и документация. Сами плагины
(браузер, зрение/клики, офис) распространяются ОТДЕЛЬНО от exe и кладутся
человеком рядом с exe в каталог plugins/ (или путь из config.json: plugins.dirs).
Так exe не растёт (GO человека 15.12.2026, HR dd699a5e, 9686f513).
"""
from .loader import (app_dir, get_plugins, plugin_tools, plugins_status,  # noqa: F401
                     reload_plugins, shutdown_all)

__all__ = ["app_dir", "get_plugins", "plugin_tools", "plugins_status",
           "reload_plugins", "shutdown_all"]

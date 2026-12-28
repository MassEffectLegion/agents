# -*- coding: utf-8 -*-
"""plugin_selfcheck_tool.py — «что подключено и почему нет» (v0.4.2, 9686f513).

Смысл: человек кладёт рядом с exe портативные модули (браузер/зрение/офис),
а агент не обязан гадать — он вызывает plugins_selfcheck и видит, что реально
загрузилось, что отвалилось и ПОЧЕМУ (путь, hash, недостающие модули).
Секретов не показывает: пути и имена — да, значения конфигов — нет.
"""
from __future__ import annotations

from ._common import ok, err

__all__ = ["plugin_selfcheck"]


def _core_tools():
    try:
        from . import TOOL_NAMES as _T
        return list(_T)
    except Exception:
        return []


def plugin_selfcheck(ctx, args: dict | None = None) -> str:
    """Диагностика подключаемых библиотек.

    args: {reload: false, name?: "browser"} — reload перечитает каталоги плагинов
          (например, человек положил файл, не перезапуская exe),
          name — вернуть карточку одного плагина целиком.
    """
    args = args or {}
    try:
        from ..plugins import loader as PL
        # Источник истины — ctx['cfg'] (AgentConfig.plugins). Чтение config.json из
        # каталога exe здесь НЕкорректно: в собранном клиенте путь другой, и selfcheck
        # соврал бы «плагинов нет» (поймано на dev-дереве, rest#15).
        raw = ctx.get("cfg")
        if raw is None:
            raw = {}
        if args.get("reload"):
            st = PL.reload_plugins(raw)
        else:
            st = PL.plugins_status(raw)
        st["core_tools_count"] = len(_core_tools())
        st["core_tools"] = _core_tools()
        plugins = st.get("plugins") or []
        brief = [{"name": p.get("name"), "version": p.get("version"),
                  "status": p.get("status"), "tools": len(p.get("tools") or []),
                  "reason": (p.get("reason") or p.get("error") or "")[:200]}
                 for p in plugins]
        names = []
        for p in plugins:
            if p.get("status") == "loaded":
                names.extend(p.get("tools") or [])
        out = {"plugins_total": len(plugins), "loaded": sum(1 for p in brief if p["status"] == "loaded"),
               "plugin_tools": names, "summary": brief,
               "search_dirs": st.get("search_dirs"), "app_dir": st.get("app_dir"),
               "hint": ("пусто = рядом с exe нет каталога plugins/ (или plugins.enabled=false). "
                        "Положите hive_plugin_*.py в <каталог exe>/plugins либо укажите "
                        "plugins.dirs; чужой каталог потребует plugins.trusted_hashes или "
                        "plugins.allow_untrusted=true."
                        if not names else "все инструменты доступны как обычные инструменты агента")}
        if args.get("name"):
            out["detail"] = [p for p in plugins if p.get("name") == args["name"]]
        if args.get("probe"):
            probes = {}
            try:
                from ..plugins import loader as _PL
                # plugins_status() вырезает служебные ключи (_module) -> берём полные записи
                for p in _PL.get_plugins(raw):
                    nm = p.get("name")
                    modname = p.get("_module")
                    if not nm or not modname:
                        continue
                    try:
                        import sys as _sys
                        mod = _sys.modules.get(modname)
                        sc = getattr(mod, "selfcheck", None) if mod else None
                        probes[nm] = sc(ctx) if callable(sc) else "нет selfcheck()"
                    except Exception as e:
                        probes[nm] = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:150])}
                out["probes"] = probes
            except Exception as e:
                out["probe_error"] = str(e)[:150]
        return ok(**out)
    except Exception as e:  # noqa: BLE001
        return err("plugins_selfcheck: %s: %s" % (type(e).__name__, e))

# -*- coding: utf-8 -*-
"""plugins/loader.py — подключаемые библиотеки (плагины) инструментов hive.

Основание (GO человека 15.12.2026, HR dd699a5e, задача 9686f513):
    «по playwright — чтобы не увеличивать exe файл, может сделаем в форме
     подключаемых библиотек (функционала)? ... в интерфейсе харнеса указать
     playwright, который будет работать только если рядом в config.json указан
     путь к playwright.dll (в которой и будет отдельный браузер портативный,
     через который человек сможет выполнить авторизацию, и агент уже сможет
     полноценно функционировать в этом браузере)»

Идея
----
Ядро exe НЕ растёт. Тяжёлый/опасный функционал (браузер, зрение/клики, офисные
форматы) живёт ВНЕШНИМИ .py-модулями рядом с exe. Если плагина нет — инструментов
просто нет (агент честно это видит через plugins_selfcheck), харнес не падает.

Контракт плагина (один .py-файл = один плагин)
----------------------------------------------
    PLUGIN = {
        "name": "browser",                  # короткое имя, латиница
        "version": "0.1",
        "description": "...",
        "requires": ["websocket"],          # модули, без которых плагин бессилен
        "tools": [
            {
                "schema": {"type": "function", "function": {...}},  # OpenAI-схема
                "handler": fn(ctx, args) -> str(JSON),              # как все tools/*
                "destructive": False,       # True => попал бы в confirm-гейт
            },
            ...
        ],
    }
Необязательные хуки: `def selfcheck(ctx) -> dict` и `def shutdown()` (вызывается
при plugins_shutdown).

Безопасность (повторяет проверенную схему trusted_scripts из 0.4.0, P0-5)
------------------------------------------------------------------------
Плагин загружается, если выполнено ЛЮБОЕ из условий:
  1) файл лежит в каталоге <каталог exe>/plugins (место, которое выбирает сам
     человек, раскладывая портативный пакет — доверие по расположению);
  2) его sha256 есть в plugins.trusted_hashes;
  3) в конфигеplugins.allow_untrusted = true (сознательный режим разработки).
Каталоги из plugins.dirs вне <exe>/plugins считаются недоверенными (п.2/п.3).
Запрет навигации/секретов — ответственность самого плагина; загрузчик фиксирует
имя, версию, путь, hash и причину отказа в plugins_selfcheck (аудируемо).

Надёжность
----------
Любая ошибка импорта/регистрации плагина НЕ попадает наружу: плагин помечается
failed с текстом ошибки, его инструменты не появляются, реестр ядра работает
как раньше. Импорт кэшируется (registry() дёргают и UI-поток, и цикл агента).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import threading

__all__ = ["get_plugins", "plugin_tools", "plugins_status", "reload", "shutdown_all"]

_LOCK = threading.RLock()
_CACHE = {"loaded": False, "plugins": [], "callables": {}, "schemas": [], "roots": []}

BUILTIN_DIRNAME = "plugins"


# ---------------------------------------------------------------- пути
def app_dir() -> str:
    """Каталог, «рядом с которым» лежит человек: exe — рядом с exe, исходники — рядом с hive_agent."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    # из исходников: loader.py лежит в <root>/hive_agent/plugins/ -> поднимаемся на 3
    here = os.path.abspath(__file__)
    return os.path.dirname(os.path.dirname(os.path.dirname(here)))


def search_dirs(cfg: dict) -> list:
    """Каталоги поиска плагинов: всегда <app>/plugins + явные пути из конфига."""
    out = [os.path.join(app_dir(), BUILTIN_DIRNAME)]
    p = (cfg or {}).get("plugins", {}) if isinstance(cfg, dict) else (getattr(cfg, "plugins", None) or {})
    for d in (p.get("dirs") or []):
        s = str(d or "").strip()
        if not s:
            continue
        if not os.path.isabs(s):
            s = os.path.join(app_dir(), s)
        if s not in out:
            out.append(s)
    return out


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


# ---------------------------------------------------------------- конфиг
def _cfg_view(cfg) -> dict:
    """cfg — весь config.json (dict) ИЛИ AgentConfig (берём .plugins)."""
    if isinstance(cfg, dict):
        p = (cfg or {}).get("plugins", {}) or {}
    else:
        p = getattr(cfg, "plugins", None) or {}
    return {
        "enabled": bool(p.get("enabled", True)),          # по умолчанию включено
        "dirs": list(p.get("dirs") or []),
        "allow_untrusted": bool(p.get("allow_untrusted", False)),
        "trusted_hashes": [str(x).lower() for x in (p.get("trusted_hashes") or [])],
        "disabled": [str(x) for x in (p.get("disabled") or [])],
        "only": [str(x) for x in (p.get("only") or [])],
    }


def _import_from_path(path: str, modname: str):
    spec = importlib.util.spec_from_file_location(modname, path)
    if spec is None or spec.loader is None:
        raise ImportError("не удалось построить spec для %s" % os.path.basename(path))
    mod = importlib.util.module_from_spec(spec)
    # регистрируем ДО exec, чтобы относительные импорты/повторные ссылки работали
    sys.modules[modname] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(modname, None)
        raise
    return mod


# ---------------------------------------------------------------- загрузка
def _scan(cfg: dict) -> list:
    """Найти кандидаты .py в каталогах поиска (без импорта)."""
    found = []
    seen = set()
    for d in search_dirs(cfg):
        try:
            if not os.path.isdir(d):
                continue
            entries = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in entries:
            if not fn.lower().endswith(".py") or fn.startswith("_"):
                continue
            full = os.path.normpath(os.path.join(d, fn))
            if full.lower() in seen:
                continue
            seen.add(full.lower())
            found.append((full, d))
    return found


def _load_one(path: str, root: str, view: dict) -> dict:
    """Загрузить один файл плагина -> карточку статуса (никогда не бросает)."""
    base = os.path.basename(path)
    rec = {"file": path, "dir": root, "name": os.path.splitext(base)[0],
           "version": "", "status": "skipped", "reason": "", "tools": [],
           "destructive": [], "sha256": _sha256(path)[:16], "requires_ok": [],
           "requires_missing": [], "error": ""}
    try:
        import importlib
        spec_ok = True
    except Exception:
        spec_ok = False
    if not spec_ok:
        rec["reason"] = "нет importlib"
        return rec

    trusted_by_dir = os.path.normcase(os.path.dirname(path)) == os.path.normcase(
        os.path.join(app_dir(), BUILTIN_DIRNAME))
    if not view["allow_untrusted"] and not trusted_by_dir:
        if rec["sha256"] and rec["sha256"] in [h[:16] for h in view["trusted_hashes"]]:
            trusted_by_dir = True
    if not trusted_by_dir:
        rec["reason"] = ("недоверенный путь (положите в <exe>/plugins, либо добавьте hash "
                         "в plugins.trusted_hashes, либо plugins.allow_untrusted=true)")
        return rec

    try:
        mod = _import_from_path(path, "hive_plugin__" + os.path.splitext(base)[0])
    except BaseException as e:  # noqa: BLE001 — плагин может поднять что угодно
        rec["status"] = "failed"
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        rec["reason"] = "импорт упал"
        return rec

    plugin = getattr(mod, "PLUGIN", None)
    if not isinstance(plugin, dict):
        rec["status"] = "failed"
        rec["reason"] = "в файле нет dict PLUGIN"
        return rec
    rec["name"] = str(plugin.get("name") or rec["name"])
    rec["version"] = str(plugin.get("version") or "")
    rec["description"] = str(plugin.get("description") or "")[:200]

    if rec["name"] in view["disabled"]:
        rec["status"] = "disabled"
        rec["reason"] = "в plugins.disabled"
        return rec
    if view["only"] and rec["name"] not in view["only"]:
        rec["status"] = "disabled"
        rec["reason"] = "не в plugins.only"
        return rec

    # требования (мягко: отсутствующий модуль = плагин не грузим, не падаем)
    for m in (plugin.get("requires") or []):
        try:
            importlib.import_module(str(m))
            rec["requires_ok"].append(str(m))
        except BaseException:  # noqa: BLE001
            rec["requires_missing"].append(str(m))
    if rec["requires_missing"]:
        rec["status"] = "unmet"
        rec["reason"] = "нет модулей: " + ", ".join(rec["requires_missing"])
        return rec

    tools = plugin.get("tools") or []
    if not isinstance(tools, list) or not tools:
        rec["status"] = "failed"
        rec["reason"] = "PLUGIN['tools'] пуст"
        return rec

    modname = mod.__name__
    for i, t in enumerate(tools):
        if not isinstance(t, dict):
            continue
        schema = t.get("schema") or {}
        fn = t.get("handler")
        fname = (((schema.get("function") or {}).get("name")) or "")
        if not fname or not callable(fn):
            continue
        if fname in _CACHE["callables"]:
            rec.setdefault("conflicts", []).append(fname)
            continue
        _CACHE["callables"][fname] = fn
        _CACHE["schemas"].append(schema)
        rec["tools"].append(fname)
        if t.get("destructive"):
            rec["destructive"].append(fname)
    # служебные хуки
    if callable(getattr(mod, "selfcheck", None)):
        rec["has_selfcheck"] = True
    if callable(getattr(mod, "shutdown", None)):
        _SHUTDOWN_HANDLERS.append((rec["name"], getattr(mod, "shutdown")))
        rec["has_shutdown"] = True
    rec["_module"] = modname
    rec["status"] = "loaded" if rec["tools"] else "failed"
    if not rec["tools"]:
        rec["reason"] = "ни один инструмент не подошёл (нет function.name или handler)"
    return rec


_SHUTDOWN_HANDLERS = []


def get_plugins(cfg: dict) -> list:
    """Загрузить (или вернуть кэш) все плагины. cfg — ВЕСЬ config.json (dict)."""
    with _LOCK:
        if _CACHE["loaded"]:
            return _CACHE["plugins"]
        view = _cfg_view(cfg)
        _CACHE["plugins"] = []
        _CACHE["callables"] = {}
        _CACHE["schemas"] = []
        _CACHE["roots"] = search_dirs(cfg)
        if not view["enabled"]:
            _CACHE["plugins"] = [{"name": "-", "status": "disabled",
                                  "reason": "plugins.enabled=false", "tools": []}]
        else:
            for path, root in _scan(cfg):
                _CACHE["plugins"].append(_load_one(path, root, view))
        _CACHE["loaded"] = True
        return _CACHE["plugins"]


def plugin_tools(cfg: dict):
    """(schemas, {name: callable}) от плагинов. Ошибки глотает get_plugins."""
    try:
        get_plugins(cfg)
    except BaseException:  # noqa: BLE001
        return [], {}
    with _LOCK:
        return list(_CACHE["schemas"]), dict(_CACHE["callables"])


def plugins_status(cfg: dict) -> dict:
    """Сжимаемая карточка для plugins_selfcheck (без секретов, с hash и причинами)."""
    plugins = []
    for r in get_plugins(cfg):
        plugins.append({k: v for k, v in r.items() if not k.startswith("_")})
    return {"app_dir": app_dir(), "search_dirs": list(_CACHE["roots"]),
            "core_tools": None, "plugins": plugins,
            "plugin_tools_total": sum(len(p.get("tools") or []) for p in plugins)}


def reload_plugins(cfg: dict) -> dict:
    with _LOCK:
        _CACHE["loaded"] = False
        shutdown_all()
    return plugins_status(cfg)


def shutdown_all():
    for name, fn in list(_SHUTDOWN_HANDLERS):
        try:
            fn()
        except BaseException:  # noqa: BLE001
            pass
    _SHUTDOWN_HANDLERS.clear()

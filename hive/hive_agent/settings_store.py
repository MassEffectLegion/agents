# -*- coding: utf-8 -*-
"""hive_agent/settings_store.py — 0.9.17 P1: настройки приложения в SQLite (app_settings).

Замечание человека №1 (КРИТИЧНО): «настройки должны храниться в БД, а не в config.json».

Что делает модуль
-----------------
* `app_settings` (v05_dev/schema_v2.sql:165) — key = dotted path ("agent.max_tokens",
  "ui.theme"), value = JSON-строка, kind ∈ general|model|path|ui|limit, updated_at.
* СЕКРЕТЫ (token / api_token / api_key / password / secret) шифруются DPAPI
  (hive_agent/dpapi.py, PREFIX "dpapi_v1:") ПЕРЕД записью и расшифровываются при
  чтении. Значения НИКОГДА не печатаются и не логируются (ни открытые, ни шифртекст).
* МИГРАЦИЯ однократная: config.json существует И app_settings пуст -> импорт всех
  ключей; флаг `schema_meta(key='migrated_v0917')`. После миграции источник правды =
  app_settings; config.json остаётся только DUMP при save (откат) и НЕ читается.
* СЛОЙ НАД hive_agent/config.py: app_settings -> dict -> AgentConfig.from_dict.
  Потребители config.json (longlive, RAG, MCP, workers, yaml-skills) не ломаются:
  config.load_config() сам спрашивает effective_config() и падает обратно на файл,
  если БД нет / не мигрировано / слой упал.
* HOT-RELOAD (человек: «переопрос настроек без перезапуска ПО»): фон-поток (1.5 c)
  считает подпись app_settings (sha1 по key|value|updated_at); при изменении
  пересобирает AgentConfig и ОБНОВЛЯЕТ ЖИВЫЕ AgentLoop (agent_loop._LIVE_LOOPS)
  НА МЕСТЕ — cfg у AgentService и у цикла один и тот же объект, поэтому лимиты,
  модель, workdirs, skills подхватываются без перезапуска exe.

Секреты: значения не попадают ни в лог, ни в repr, ни в отчёт. Для диагностики —
только имена ключей и длины.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import threading
import time

from . import dpapi as _dpapi

__all__ = [
    "MIGRATION_FLAG", "POLL_INTERVAL_SEC", "SettingsStore",
    "flatten", "unflatten", "is_secret_key", "classify_kind",
    "default_db_path", "migrate_from_config_json", "effective_config",
    "load_agent_config", "save_config_dict", "apply_to_live_loops",
    "SettingsWatcher", "ensure_watcher", "stop_watcher",
    "register_reload_callback", "watcher_status",
]

MIGRATION_FLAG = "migrated_v0917"
# 0.9.20 (HTQ 19676504): флаг однократной миграции level/level_opts -> agents[].
MIGRATION_FLAG_0920 = "migrated_v0920"
POLL_INTERVAL_SEC = 1.5          # человек: «переопрос настроек» 1-2 c
_KINDS = ("general", "model", "path", "ui", "limit")

# Секретные ЛИСТЬЯ dotted-пути. Внимание: "max_tokens"/"max_context_tokens" —
# НЕ секреты (окончание "_tokens", а не "_token").
_SECRET_LEAF = {
    "token", "api_token", "api_key", "apikey", "access_token", "refresh_token",
    "password", "passwd", "pwd", "secret", "client_secret", "private_key",
}
_SECRET_SUFFIX = ("_token", "_password", "_passwd", "_secret", "_api_key")

_LIMIT_LEAF = {
    "max_tokens", "max_steps", "max_context_tokens", "max_tool_result_chars",
    "temperature", "cycle_restart_percent", "cycle_restart_tokens",
    "context_keep_tail", "request_timeout", "retry_max", "confirm_timeout_sec",
    "gen_n", "gen_size", "limits_enabled", "max_minutes", "max_cost_rub",
}
_MODEL_LEAF = {
    "model", "chat_model", "vision_model", "vision_fallbacks", "gen_model",
    "quality_model", "rag_model", "rerank_model", "rerank_enabled",
}
_PATH_LEAF = {
    "api_url", "api_base", "db_path", "log_dir", "sub_db_path", "extra_db_path",
    "workdirs", "rag_api_base", "db_api_url", "skills_dir",
}
_UI_LEAF = {"theme", "font_scale", "lang", "language"}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def is_secret_key(key) -> bool:
    """True, если значение ключа — секрет (шифруется DPAPI, не печатается)."""
    leaf = str(key or "").rsplit(".", 1)[-1].strip().lower()
    if not leaf:
        return False
    if leaf in _SECRET_LEAF:
        return True
    return any(leaf.endswith(s) for s in _SECRET_SUFFIX)


def classify_kind(key) -> str:
    """kind для app_settings.kind (CHECK: general|model|path|ui|limit)."""
    k = str(key or "")
    leaf = k.rsplit(".", 1)[-1].strip().lower()
    if k.startswith("ui.") or leaf in _UI_LEAF:
        return "ui"
    if leaf in _LIMIT_LEAF:
        return "limit"
    if leaf in _MODEL_LEAF:
        return "model"
    if leaf in _PATH_LEAF:
        return "path"
    return "general"


def flatten(d, prefix: str = "") -> dict:
    """Вложенный dict -> {"a.b.c": value}. Списки/скаляры — листья, {} — пропуск."""
    out = {}
    if not isinstance(d, dict):
        return out
    for k, v in d.items():
        key = ("%s.%s" % (prefix, k)) if prefix else str(k)
        if isinstance(v, dict) and v:
            out.update(flatten(v, key))
        elif isinstance(v, dict):
            continue                      # пустая секция не пишется
        else:
            out[key] = v
    return out


def unflatten(flat: dict) -> dict:
    """{"a.b.c": value} -> вложенный dict."""
    out = {}
    for key, v in (flat or {}).items():
        parts = str(key).split(".")
        cur = out
        for p in parts[:-1]:
            nxt = cur.get(p)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[p] = nxt
            cur = nxt
        cur[parts[-1]] = v
    return out


def _unprotect(key, value):
    """Расшифровать секрет при чтении. Битый шифртекст -> "" (не отдаём наружу)."""
    if is_secret_key(key) and isinstance(value, str) and _dpapi.is_protected(value):
        try:
            plain = _dpapi.unprotect(value)
        except Exception:  # noqa: BLE001
            plain = None
        return plain if isinstance(plain, str) else ""
    return value


def _protect(key, value):
    """Зашифровать секрет перед записью. DPAPI недоступен -> как есть (fallback)."""
    if is_secret_key(key) and isinstance(value, str) and value \
            and not _dpapi.is_protected(value):
        try:
            p = _dpapi.protect(value)
        except Exception:  # noqa: BLE001
            p = None
        if p:
            return p
    return value


def default_db_path(cfg_path: str) -> str:
    """Путь к БД настроек: db.path из config.json (относительно каталога конфига)
    либо <каталог конфига>/hive.db. Пустой cfg_path -> "" (БД не определить)."""
    if not cfg_path:
        return ""
    base = os.path.dirname(os.path.abspath(cfg_path))
    rel = "hive.db"
    try:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            db = data.get("db")
            if isinstance(db, dict) and str(db.get("path") or "").strip():
                rel = str(db["path"]).strip()
    except Exception:  # noqa: BLE001
        rel = "hive.db"
    return rel if os.path.isabs(rel) else os.path.join(base, rel)


# --------------------------------------------------------------------------- #
# SettingsStore — доступ к app_settings
# --------------------------------------------------------------------------- #

_DDL = (
    "CREATE TABLE IF NOT EXISTS app_settings ("
    " key TEXT PRIMARY KEY,"
    " value TEXT NOT NULL,"
    " kind TEXT NOT NULL DEFAULT 'general'"
    "   CHECK (kind IN ('general','model','path','ui','limit')),"
    " updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')))",
    "CREATE TABLE IF NOT EXISTS schema_meta ("
    " key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')",
)


class SettingsStore:
    """app_settings как key-value (dotted path -> JSON). Секреты — через DPAPI."""

    def __init__(self, db_path: str):
        self.db_path = str(db_path or "")
        self._lock = threading.RLock()
        self._con = None
        if self.db_path:
            self._ensure()

    # ---------- соединение ----------
    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error:
            pass
        return con

    def _ensure(self):
        with self._lock:
            if self._con is None:
                self._con = self._connect()
            for ddl in _DDL:
                try:
                    self._con.execute(ddl)
                except sqlite3.Error:
                    pass
            try:
                self._con.commit()
            except sqlite3.Error:
                pass

    def close(self):
        with self._lock:
            try:
                if self._con is not None:
                    self._con.close()
            except sqlite3.Error:
                pass
            self._con = None

    # ---------- чтение ----------
    def all_flat(self) -> dict:
        """Все настройки: {dotted_key: value} (секреты расшифрованы)."""
        with self._lock:
            try:
                rows = self._con.execute(
                    "SELECT key, value FROM app_settings ORDER BY key").fetchall()
            except sqlite3.Error:
                return {}
        out = {}
        for r in rows:
            try:
                v = json.loads(r["value"])
            except Exception:  # noqa: BLE001
                v = r["value"]
            out[r["key"]] = _unprotect(r["key"], v)
        return out

    def get(self, key: str, default=None):
        with self._lock:
            try:
                row = self._con.execute(
                    "SELECT value FROM app_settings WHERE key=?", (str(key),)).fetchone()
            except sqlite3.Error:
                return default
        if row is None:
            return default
        try:
            v = json.loads(row["value"])
        except Exception:  # noqa: BLE001
            v = row["value"]
        return _unprotect(key, v)

    # ---------- 0.9.20 (HTQ 19676504): мультиагентность ----------
    def get_agents(self) -> list:
        """0.9.20: список агентов (<=5) из app_settings['agents']."""
        return norm_agents(self.get("agents", []))

    def get_extra_team(self) -> dict:
        """0.9.20: доп. команда (3..5) из app_settings['extra_team']."""
        return norm_extra_team(self.get("extra_team", {}))

    def get_workers_enabled(self) -> bool:
        """0.9.20: гейт воркеров (дефолт False)."""
        return bool(self.get("workers_enabled", False))

    def is_empty(self) -> bool:
        with self._lock:
            try:
                return self._con.execute(
                    "SELECT 1 FROM app_settings LIMIT 1").fetchone() is None
            except sqlite3.Error:
                return True

    def count(self) -> int:
        with self._lock:
            try:
                return int(self._con.execute(
                    "SELECT COUNT(*) AS n FROM app_settings").fetchone()["n"])
            except sqlite3.Error:
                return 0

    def signature(self) -> str:
        """Подпись состояния app_settings (key|value|updated_at) — триггер hot-reload.

        Ловит и UPDATE, сделанный ИЗВНЕ без обновления updated_at (человек/другой
        процесс): сравнивается содержимое, а не только max(updated_at).
        """
        with self._lock:
            try:
                rows = self._con.execute(
                    "SELECT key, value, updated_at FROM app_settings"
                    " ORDER BY key").fetchall()
            except sqlite3.Error:
                return ""
        h = hashlib.sha1()
        for r in rows:
            h.update(("%s\x1f%s\x1f%s\x1e" % (r["key"], r["value"],
                                              r["updated_at"])).encode("utf-8"))
        return h.hexdigest()

    def max_updated_at(self) -> str:
        with self._lock:
            try:
                row = self._con.execute(
                    "SELECT MAX(updated_at) AS m FROM app_settings").fetchone()
            except sqlite3.Error:
                return ""
        return str((row["m"] if row else "") or "")

    def as_dict(self) -> dict:
        """Вложенный dict настроек (как config.json) — вход AgentConfig.from_dict."""
        return unflatten(self.all_flat())

    # ---------- запись ----------
    def set(self, key: str, value, kind: str | None = None) -> bool:
        return self.set_many({str(key): value}, kind=kind) == 1

    def set_many(self, flat: dict, kind: str | None = None) -> int:
        """Записать пачку ключей (UPSERT). Секреты шифруются DPAPI. -> сколько записано."""
        if not isinstance(flat, dict) or not flat:
            return 0
        n = 0
        with self._lock:
            for key, raw in flat.items():
                k = str(key)
                v = _protect(k, raw)
                try:
                    js = json.dumps(v, ensure_ascii=False)
                except (TypeError, ValueError):
                    continue
                kd = kind if kind in _KINDS else classify_kind(k)
                try:
                    self._con.execute(
                        "INSERT INTO app_settings (key, value, kind, updated_at)"
                        " VALUES (?,?,?, strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))"
                        " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                        " kind=excluded.kind,"
                        " updated_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now')",
                        (k, js, kd))
                    n += 1
                except sqlite3.Error:
                    continue
            try:
                self._con.commit()
            except sqlite3.Error:
                pass
        return n

    def delete(self, key: str) -> bool:
        with self._lock:
            try:
                cur = self._con.execute(
                    "DELETE FROM app_settings WHERE key=?", (str(key),))
                self._con.commit()
                return bool(cur.rowcount)
            except sqlite3.Error:
                return False

    def save_dict(self, nested: dict) -> dict:
        """Полная замена набора настроек вложенным dict (как config.json).

        Ключи, которых больше нет в dict, УДАЛЯЮТСЯ (иначе «снятая» настройка
        продолжала бы жить в БД). -> {"written": n, "deleted": m}
        """
        flat = flatten(nested or {})
        written = self.set_many(flat)
        deleted = 0
        with self._lock:
            try:
                have = [r["key"] for r in self._con.execute(
                    "SELECT key FROM app_settings").fetchall()]
            except sqlite3.Error:
                have = []
            for k in have:
                if k not in flat:
                    try:
                        self._con.execute("DELETE FROM app_settings WHERE key=?", (k,))
                        deleted += 1
                    except sqlite3.Error:
                        pass
            try:
                self._con.commit()
            except sqlite3.Error:
                pass
        return {"written": written, "deleted": deleted}

    # ---------- schema_meta ----------
    def meta_get(self, key: str, default: str = "") -> str:
        with self._lock:
            try:
                row = self._con.execute(
                    "SELECT value FROM schema_meta WHERE key=?", (str(key),)).fetchone()
            except sqlite3.Error:
                return default
        return str(row["value"]) if row is not None else default

    def meta_set(self, key: str, value: str) -> bool:
        with self._lock:
            try:
                self._con.execute(
                    "INSERT INTO schema_meta (key, value) VALUES (?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(key), str(value)))
                self._con.commit()
                return True
            except sqlite3.Error:
                return False


# --------------------------------------------------------------------------- #
# Миграция config.json -> app_settings (ОДНОКРАТНО)
# --------------------------------------------------------------------------- #

def migrate_from_config_json(cfg_path: str, store: SettingsStore | None = None,
                             db_path: str | None = None) -> dict:
    """Однократный импорт config.json в app_settings.

    Правила (ТЗ P1):
      * флаг schema_meta['migrated_v0917'] уже стоит -> ничего не делаем;
      * app_settings НЕ пуст -> НЕ затираем (чужие/уже сохранённые настройки
        человека важнее файла), только ставим флаг;
      * config.json есть И app_settings пуст -> импорт ВСЕХ ключей (включая
        существующие значения человека: max_tokens=2048/500000 и т.п.);
      * config.json нет -> миграции нет (новая установка: дефолты AgentConfig,
        max_tokens=500000 — senior-решение P10-v2, НЕ откатывать к 4096).
    Возврат: {"migrated": bool, "reason": str, "keys": int, "db": path}
    """
    info = {"migrated": False, "reason": "", "keys": 0, "db": ""}
    try:
        if store is None:
            dbp = db_path or default_db_path(cfg_path)
            if not dbp:
                info["reason"] = "no_db_path"
                return info
            store = SettingsStore(dbp)
        info["db"] = store.db_path
        if store.meta_get(MIGRATION_FLAG) == "1":
            info["reason"] = "already_migrated"
            return info
        if not cfg_path or not os.path.isfile(cfg_path):
            info["reason"] = "no_config_json"
            return info
        if not store.is_empty():
            store.meta_set(MIGRATION_FLAG, "1")
            info["reason"] = "app_settings_not_empty"
            return info
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        flat = flatten(data)
        if not flat:
            info["reason"] = "empty_config_json"
            return info
        n = store.set_many(flat)
        store.meta_set(MIGRATION_FLAG, "1")
        info.update({"migrated": True, "reason": "imported", "keys": n})
        return info
    except Exception as e:  # noqa: BLE001
        info["reason"] = "%s: %s" % (type(e).__name__, e)
        return info


# --------------------------------------------------------------------------- #
# 0.9.20 (HTQ 19676504): мультиагентность — 5 слотов агентов вместо уровней
# --------------------------------------------------------------------------- #

AGENTS_MAX = 5
AGENTS_DEFAULT_NAMES = ("alfa", "bravo", "gemma", "delta1", "delta2")
EXTRA_TEAM_ROLES = ("coordinator", "reviewer", "executor")
EXTRA_TEAM_MIN, EXTRA_TEAM_MAX = 3, 5
_EXTRA_TEAM_ROLE_MAX = {"coordinator": 1, "reviewer": 5, "executor": 3}


def _int_in(v, lo: int, hi: int, default: int) -> int:
    """int в диапазоне lo..hi, иначе default (никогда не бросает)."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return n if lo <= n <= hi else default


def norm_agents(raw) -> list:
    """0.9.20: нормализация app_settings['agents'] -> список словарей (<=5).

    Никогда не бросает: мусор -> ближайший дефолт контракта.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = []
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for i, it in enumerate(list(raw)[:AGENTS_MAX]):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip() or AGENTS_DEFAULT_NAMES[i]
        out.append({
            "name": name[:64],
            "model": str(it.get("model") or "").strip(),
            "context_usage_percent": _int_in(
                it.get("context_usage_percent"), 50, 100, 95),
            "controlled_restart_threshold": _int_in(
                it.get("controlled_restart_threshold"), 50, 100, 80),
            "completion_max_tokens": _int_in(
                it.get("completion_max_tokens"), 256, 1000000, 1000000),
            "min_tool_calls_for_controlled_restart": _int_in(
                it.get("min_tool_calls_for_controlled_restart"), 1, 50, 3),
            "enabled": bool(it.get("enabled", True)),
        })
    return out


def norm_extra_team(raw) -> dict:
    """0.9.20: доп. команда 3..5 агентов с ролями.

    Валидация ролей: coordinator <= 1, reviewer >= 1, executor <= 3.
    Никогда не бросает.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    members = []
    for it in (raw.get("members") or [])[:EXTRA_TEAM_MAX]:
        if not isinstance(it, dict):
            continue
        role = str(it.get("role") or "").strip().lower()
        if role not in EXTRA_TEAM_ROLES:
            role = "executor"
        members.append({"name": str(it.get("name") or "").strip()[:64],
                        "role": role,
                        "model": str(it.get("model") or "").strip()})
    seen = {"coordinator": 0, "reviewer": 0, "executor": 0}
    kept = []
    for m in members:
        r = m["role"]
        if seen[r] >= _EXTRA_TEAM_ROLE_MAX[r]:
            continue
        seen[r] += 1
        kept.append(m)
    return {"enabled": bool(raw.get("enabled", False)), "members": kept}


def migrate_v0920(store) -> dict:
    """0.9.20: однократная миграция level/level_opts -> agents[].

    Флаг schema_meta['migrated_v0920'] (шаблон — migrated_v0917).
    basic=1 / mid=2 / high=3 включённых агента; name/model из старого
    level_opts.models (agent / agent_b / coordinator). Назад не откат.
    Возврат: {"migrated": bool, "reason": str, "agents": int}.
    """
    info = {"migrated": False, "reason": "", "agents": 0}
    try:
        if store.meta_get(MIGRATION_FLAG_0920) == "1":
            info["reason"] = "already_migrated"
            return info
        flat = store.all_flat()
        if "agents" not in flat:
            lv = str(flat.get("engine.level") or flat.get("agent.level")
                     or "basic").strip().lower()
            lv = {"medium": "mid"}.get(lv, lv)
            n = {"basic": 1, "mid": 2, "high": 3}.get(lv, 1)
            models = flat.get("agent.level_opts.models")
            if isinstance(models, str):
                try:
                    models = json.loads(models)
                except Exception:  # noqa: BLE001
                    models = {}
            if not isinstance(models, dict):
                models = {}
            src = [models.get("agent"), models.get("agent_b"),
                   models.get("coordinator")]
            agents = []
            for i in range(n):
                agents.append({
                    "name": AGENTS_DEFAULT_NAMES[i],
                    "model": str(src[i] or src[0] or "").strip(),
                    "context_usage_percent": 95,
                    "controlled_restart_threshold": 80,
                    "completion_max_tokens": 1000000,
                    "min_tool_calls_for_controlled_restart": 3,
                    "enabled": True,
                })
            store.set_many({"agents": agents})
            info.update({"migrated": True, "reason": "from_level",
                         "agents": len(agents)})
        else:
            info["reason"] = "agents_present"
        if "extra_team" not in flat:
            store.set_many({"extra_team": {"enabled": False, "members": []}})
        if "workers_enabled" not in flat:
            store.set_many({"workers_enabled": False})
        store.meta_set(MIGRATION_FLAG_0920, "1")
        return info
    except Exception as e:  # noqa: BLE001
        info["reason"] = "%s: %s" % (type(e).__name__, e)
        return info


def effective_config(cfg_path: str, file_dict: dict | None = None) -> dict | None:
    """Действующий конфиг: app_settings (SQLite) как ИСТОЧНИК ПРАВДЫ.

    None -> слоя нет (БД отсутствует / пусто / ошибка) => вызывающий код читает
    config.json как раньше (нулевая регрессия для старых сборок и потребителей).
    При первом вызове выполняет однократную миграцию и поднимает watcher.
    """
    try:
        dbp = default_db_path(cfg_path)
        if not dbp or not os.path.isfile(dbp):
            return None
        store = SettingsStore(dbp)
        try:
            migrate_from_config_json(cfg_path, store)
            migrate_v0920(store)   # 0.9.20 (HTQ 19676504)
            if store.is_empty():
                return None
            d = store.as_dict()
        finally:
            store.close()
        if not d:
            return None
        # 0.9.20 (HTQ 19676504): мультиагентность — нормализованные поля.
        d["agents"] = norm_agents(d.get("agents"))
        d["extra_team"] = norm_extra_team(d.get("extra_team"))
        d.setdefault("workers_enabled", False)
        ensure_watcher(cfg_path, dbp)
        return d
    except Exception:  # noqa: BLE001
        return None


def load_agent_config(cfg_path: str, db_path: str | None = None,
                      model: str | None = None, workdirs: list | None = None):
    """AgentConfig из app_settings (слой над config.AgentConfig.from_dict).

    Нет БД/не мигрировано -> config.json (как раньше).
    """
    from .config import AgentConfig, load_config
    d = None
    try:
        if db_path:
            store = SettingsStore(db_path)
            try:
                migrate_from_config_json(cfg_path, store)
                migrate_v0920(store)   # 0.9.20 (HTQ 19676504)
                if not store.is_empty():
                    d = store.as_dict()
            finally:
                store.close()
        else:
            d = effective_config(cfg_path)
    except Exception:  # noqa: BLE001
        d = None
    if not d:
        d = load_config(cfg_path) or {}
    return AgentConfig.from_dict(d, model=model, workdirs=workdirs)


def save_config_dict(cfg_path: str, nested: dict, db_path: str | None = None,
                     dump: bool = True) -> dict:
    """Сохранить настройки: app_settings (правда) + DUMP config.json (откат).

    Секреты в дампе шифруются DPAPI (как в 0.9.15.1). Атомарно: .tmp -> os.replace.
    """
    info = {"ok": False, "written": 0, "deleted": 0, "dump": "", "error": ""}
    try:
        dbp = db_path or default_db_path(cfg_path)
        if not dbp:
            info["error"] = "no_db_path"
            return info
        store = SettingsStore(dbp)
        try:
            res = store.save_dict(nested or {})
            store.meta_set(MIGRATION_FLAG, "1")
        finally:
            store.close()
        info.update({"written": res["written"], "deleted": res["deleted"]})
        if dump and cfg_path:
            flat = flatten(nested or {})
            safe = {k: _protect(k, v) for k, v in flat.items()}
            tmp = cfg_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(unflatten(safe), f, ensure_ascii=False, indent=2)
            os.replace(tmp, cfg_path)
            info["dump"] = cfg_path
        info["ok"] = True
        return info
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        return info


# --------------------------------------------------------------------------- #
# HOT-RELOAD: живая AgentService/AgentLoop без перезапуска ПО
# --------------------------------------------------------------------------- #

_CALLBACKS = []
_CB_LOCK = threading.RLock()
_WATCHER = None
_WATCHER_LOCK = threading.RLock()


def register_reload_callback(cb) -> bool:
    """Подписаться на hot-reload настроек: cb(new_cfg, settings_dict)."""
    if not callable(cb):
        return False
    with _CB_LOCK:
        if cb not in _CALLBACKS:
            _CALLBACKS.append(cb)
    return True


def _copy_cfg_fields(dst, src) -> list:
    """Перенести значения dataclass-полей src в ЖИВОЙ объект dst (на месте).

    На месте — принципиально: AgentService.cfg и AgentLoop.cfg это ОДИН объект,
    поэтому лимиты/модель/workdirs/skills меняются без перезапуска и без
    пересоздания сервиса. Динамические атрибуты (human_prompt, cred_write) не
    трогаем — их нет среди полей dataclass.
    """
    changed = []
    for f in dataclasses.fields(src):
        try:
            new = getattr(src, f.name)
            old = getattr(dst, f.name, None)
            if old != new:
                setattr(dst, f.name, new)
                changed.append(f.name)
        except Exception:  # noqa: BLE001
            continue
    return changed


def _refresh_loop_tools(lp) -> None:
    """Пересобрать schemas/callables живого цикла (tools_allowed/skill изменились)."""
    try:
        from . import tools as _tr
        sch, call = _tr.registry(lp.cfg)
        allow = set(getattr(lp.cfg, "tools_allowed", None) or [])
        if allow:
            sch = [s for s in sch if s.get("function", {}).get("name") in allow]
            call = {k: v for k, v in call.items() if k in allow}
        lp.schemas, lp.callables = sch, call
    except Exception:  # noqa: BLE001
        pass


def apply_to_live_loops(new_cfg) -> dict:
    """Обновить cfg ВСЕХ живых AgentLoop (agent_loop._LIVE_LOOPS) на месте.

    -> {"loops": n, "changed": [имена полей]}
    """
    out = {"loops": 0, "changed": []}
    try:
        from . import agent_loop as _al
        loops = _al._all_live_loops()
    except Exception:  # noqa: BLE001
        return out
    changed_all = []
    for lp in loops:
        try:
            cfg = getattr(lp, "cfg", None)
            if cfg is None:
                continue
            before = (getattr(cfg, "tools_allowed", None), getattr(cfg, "skill", None))
            ch = _copy_cfg_fields(cfg, new_cfg)
            out["loops"] += 1
            for c in ch:
                if c not in changed_all:
                    changed_all.append(c)
            after = (getattr(cfg, "tools_allowed", None), getattr(cfg, "skill", None))
            if before != after:
                _refresh_loop_tools(lp)
        except Exception:  # noqa: BLE001
            continue
    out["changed"] = changed_all
    return out


class SettingsWatcher(threading.Thread):
    """Фон-поток: app_settings изменились -> живой cfg обновлён (<= 1.5 c)."""

    def __init__(self, cfg_path: str, db_path: str,
                 interval: float = POLL_INTERVAL_SEC):
        super().__init__(name="hive-settings-watch", daemon=True)
        self.cfg_path = cfg_path
        self.db_path = db_path
        self.interval = max(0.2, float(interval or POLL_INTERVAL_SEC))
        self._stop_ev = threading.Event()
        self.reloads = 0
        self.last_error = ""
        self.last_sig = ""
        self.last_reload_at = 0.0
        self.last_changed = []

    def run(self) -> None:
        store = None
        try:
            store = SettingsStore(self.db_path)
            self.last_sig = store.signature()
            while not self._stop_ev.wait(self.interval):
                try:
                    sig = store.signature()
                    if not sig or sig == self.last_sig:
                        continue
                    self.last_sig = sig
                    d = store.as_dict()
                    if not d:
                        continue
                    from .config import AgentConfig
                    new_cfg = AgentConfig.from_dict(d)
                    res = apply_to_live_loops(new_cfg)
                    self.last_changed = res.get("changed") or []
                    with _CB_LOCK:
                        cbs = list(_CALLBACKS)
                    for cb in cbs:
                        try:
                            cb(new_cfg, d)
                        except Exception:  # noqa: BLE001
                            continue
                    self.reloads += 1
                    self.last_reload_at = time.time()
                except Exception as e:  # noqa: BLE001
                    self.last_error = "%s: %s" % (type(e).__name__, e)
        except Exception as e:  # noqa: BLE001
            self.last_error = "%s: %s" % (type(e).__name__, e)
        finally:
            try:
                if store is not None:
                    store.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        self._stop_ev.set()


def ensure_watcher(cfg_path: str, db_path: str,
                   interval: float = POLL_INTERVAL_SEC) -> SettingsWatcher | None:
    """Поднять watcher (идемпотентно). Hive-настройка HIVE_SETTINGS_WATCH=0 — выкл."""
    global _WATCHER
    if str(os.environ.get("HIVE_SETTINGS_WATCH", "1")).strip() in ("0", "false", "off"):
        return None
    with _WATCHER_LOCK:
        w = _WATCHER
        if w is not None and w.is_alive():
            return w
        try:
            w = SettingsWatcher(cfg_path, db_path, interval=interval)
            w.start()
            _WATCHER = w
            return w
        except Exception:  # noqa: BLE001
            return None


def stop_watcher() -> None:
    global _WATCHER
    with _WATCHER_LOCK:
        w = _WATCHER
        _WATCHER = None
    if w is not None:
        try:
            w.stop()
        except Exception:  # noqa: BLE001
            pass


def watcher_status() -> dict:
    """Диагностика hot-reload (для selfcheck/тестов; секретов не содержит)."""
    w = _WATCHER
    if w is None:
        return {"running": False}
    return {"running": bool(w.is_alive()), "interval": w.interval,
            "reloads": w.reloads, "last_changed": list(w.last_changed),
            "last_reload_at": w.last_reload_at, "last_error": w.last_error,
            "db": w.db_path}

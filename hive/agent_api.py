# -*- coding: utf-8 -*-
"""agent_api_m2.py — методы JsApi для вкладки «Агент» (S4, f4469eda) + M1 + M2.

M2 движка hive 0.6.0 (задача 4077ddd8, HTQ a7f9b5fc): «Диспетчер + пул
потоков (max_parallel из S7)». Файл — ПОЛНЫЙ файл на базе `agent_api_m1.py`
(523 стр.); изменения ТОЛЬКО аддитивные (старые ключи ответов сохранены):

  * `agent_start(model, workdirs, task, config, task_id=None)`:
      - `config["engine"]["queue"] is False` -> ветка «без очереди» (одиночный
        запуск 0.5.x): поведение M1/0.5.x ПОБАЙТОВО, guard «агент уже работает»
        НА МЕСТЕ (регресс test_backcompat_053.py);
      - `task_id` передан (аргументом или `config["task_id"]`) -> путь M1:
        `claim_task` / `claim_next` (совместимость с UI 0.6.0-M1);
      - `task_id` НЕ передан -> **очередь как единственный вход**: ленивый
        синглтон диспетчера `self._agent_dispatcher` -> `dispatcher.submit(...)`
        -> `{ok, task_id, session_id, max_parallel, queued}`. Guard «агент уже
        работает» СНЯТ: второй и третий запуск ставятся в очередь и работают
        параллельно (до `max_parallel`).
  * `agent_poll(task_id=None, since_id=0)` -> `{events (каждое с task_id),
    tasks[], running, status, usage, error, max_parallel, n_active, since_id}`.
    СТАРЫЕ ключи (`events/running/status/usage/error`) НЕ удалены (UI 0.5.x).
    При недоступном диспетчере — прежний путь M1 (дренаж self._agent_events).
  * `agent_stop(task_id=None)`: `None` -> остановить ВСЕ (backward-compat
    0.5.x), иначе одну задачу (`dispatcher.cancel`). Возврат `{ok, canceled[]}`.
  * `agent_tasks()` -> `dispatcher.snapshot()` (карточки UI, M5).
  * Гонка confirm (спека §Б.1.2 п.3): ключ `_agent_pending` -> `(task_id,
    tool_call_id)`; `tool_confirm(tool_call_id, allow, decision, task_id=None)`
    при `task_id=None` ищет единственный pending с этим `tool_call_id`
    (старый UI работает), иначе — точное попадание.
  * Чистые хелперы уровня модуля (тестируются без tkinter/сети/sqlite):
    `_m2_level_of`, `_m2_max_parallel`, `_m2_queue_enabled`, `_m2_pending_key`,
    `_m2_pick_pending_key`.

Диспетчер (`kg_dispatcher.Dispatcher`, контракт §Б.1.1–Б.1.3, пишет key_qlm53):
`start() / stop() / submit(...) -> int / cancel(task_id) -> bool /
running_count() -> int / snapshot() -> dict / poll(task_id=None, since_id=0,
limit=500) -> dict / wait_idle(timeout)`. Импорт `kg_dispatcher` — ТОЛЕРАНТНЫЙ:
ImportError -> `{ok: False, message: "движок 0.7.0 недоступен: ..."}`, UI не падает.

ОДИН общий `Store` на процесс (`self._agent_store`) — диспетчеру передаётся он
же, новые `Store` не создаются (§А.4 контракта: M4 per-thread Store ещё не
сделана; записи из N потоков сериализуются на `Store._lock` (RLock) + WAL).

Добавляются в класс JsApi (hive_client.py) как mixin или напрямую.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

# Импорт пакета агента (опционально — если пакет не найден, вкладка отключается)
try:
    from hive_agent import AgentLoop, AgentConfig, Store
    from hive_agent.config import load_config, mask_secret
    HAVE_AGENT = True
    AGENT_IMPORT_ERROR = ""
except Exception as e:
    HAVE_AGENT = False
    AGENT_IMPORT_ERROR = str(e)


# --------------------------------------------------------------------------- #
# M1 (0.6.0): очередь как единственный вход — чистые хелперы (без сети/UI)
# --------------------------------------------------------------------------- #
# Контракт M1 (4077ddd8_m1_coord.md, слой очереди пишет key_qlm53):
#   claim_next(worker_id=None, lease_sec=300) -> dict | None
#   claim_task(task_id, worker_id=None, lease_sec=300) -> dict | None
#   renew_lease / reap_expired / finish / cancel — см. kg_queue.py
# Хелперы вынесены на уровень модуля, чтобы их можно было проверить без
# tkinter/сети/sqlite (test_backcompat_053.py).

def _has_task_id(config, task_id):
    """Есть ли task_id (аргумент или config["task_id"]). Пустая строка = нет."""
    tid = task_id
    if tid is None and isinstance(config, dict):
        tid = config.get("task_id")
    if tid is None:
        return False
    return bool(str(tid).strip())


def _worker_id():
    """worker_id процесса для lease: hive-<host>-<pid>."""
    try:
        import socket
        return "hive-%s-%d" % (socket.gethostname(), os.getpid())
    except Exception:  # noqa: BLE001
        return "hive-%d" % os.getpid()


def _lease_sec(config):
    """Срок lease в секундах (config["lease_sec"], по умолчанию 300)."""
    try:
        v = int((config or {}).get("lease_sec", 300))
    except (TypeError, ValueError):
        v = 300
    return v if v > 0 else 300


def _resolve_queue_entry(config, task_id, queue_obj, worker_id=None, lease_sec=300):
    """Чистый хелпер выбора входа M1. Возврат: (task_row|None, message|None).

    (None, None)  -> task_id не передан: путь 0.5.x, очередь НЕ вызывается;
    (dict, None)  -> задача взята из очереди (claim_task / claim_next);
    (None, str)   -> ошибка очереди (нет задачи / занята / lease) — UI не падает.
    """
    tid = task_id
    if tid is None and isinstance(config, dict):
        tid = config.get("task_id")
    if tid is None or not str(tid).strip():
        return None, None
    if queue_obj is None:
        return None, "очередь недоступна (kg_queue не загружен)"
    tid_s = str(tid).strip()
    try:
        if tid_s.lower() == "auto":
            row = queue_obj.claim_next(worker_id, lease_sec)
            if not row:
                return None, "очередь пуста: нет готовых задач (claim_next -> None)"
            return dict(row), None
        claim_task = getattr(queue_obj, "claim_task", None)
        if callable(claim_task):
            row = claim_task(int(tid_s), worker_id, lease_sec)
            if not row:
                return None, ("задача %s не взята: не найдена, уже занята или "
                              "терминальна" % tid_s)
            return dict(row), None
        # fallback, если claim_task ещё не появился в kg_queue: claim_next + сверка id
        row = queue_obj.claim_next(worker_id, lease_sec)
        if not row:
            return None, "очередь пуста: задача %s не взята" % tid_s
        row = dict(row)
        if str(row.get("id")) != tid_s:
            return None, ("claim_next вернул задачу %s вместо запрошенной %s "
                          "(claim_task недоступен)" % (row.get("id"), tid_s))
        return row, None
    except Exception as e:  # noqa: BLE001
        return None, "ошибка очереди: %s: %s" % (type(e).__name__, e)


# --------------------------------------------------------------------------- #
# M2 (0.6.0): диспетчер + пул потоков — чистые хелперы (без tkinter/сети)
# --------------------------------------------------------------------------- #
# Контракт M2 (4077ddd8_m2_coord.md §Б.2.1):
#   max_parallel = 1-я компонента kg_settings.MODE_MAX[level] -> 1/2/3
#   (2-я компонента — потолок worker_jobs ВНУТРИ задачи, НЕ число задач).
# Импорт kg_settings/kg_dispatcher — толерантный: без них работает fallback.

_M2_FALLBACK_MAX = {"basic": 1, "mid": 2, "high": 3}
_M2_MODE_ALIASES = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}


def _m2_level_of(config, cfg=None):
    """Уровень S7 (basic|mid|high) для запуска.

    Порядок: config["level"] -> cfg["engine"]["level"] -> cfg["level"] -> "basic".
    Возврат — нормализованное имя (basic|mid|high).
    """
    cands = []
    if isinstance(config, dict):
        cands.append(config.get("level"))
        eng = config.get("engine")
        if isinstance(eng, dict):
            cands.append(eng.get("level"))
    if isinstance(cfg, dict):
        eng = cfg.get("engine")
        if isinstance(eng, dict):
            cands.append(eng.get("level"))
        cands.append(cfg.get("level"))
    for v in cands:
        if v is not None and str(v).strip():
            return _M2_MODE_ALIASES.get(str(v).strip().lower(), "basic")
    return "basic"


# --------------------------------------------------------------------------- #
# 0.9.20 (HTQ 19676504): мультиагентность — нормализация agents/extra_team
# --------------------------------------------------------------------------- #

_AGENTS_MAX_0920 = 5
_AGENTS_DEFAULT_NAMES_0920 = ("alfa", "bravo", "gemma", "charlie", "foxtrot")  # 0.9.20 fix5 (HR a96d2fc3)
_EXTRA_ROLES_0920 = ("coordinator", "reviewer", "executor")
_EXTRA_ROLE_MAX_0920 = {"coordinator": 5, "reviewer": 5, "executor": 5}  # 0.9.20 fix5: свободные роли (лимит 5)


def _int_in_0920(v, lo, hi, default):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return n if lo <= n <= hi else default


def _agents_0920(cfg) -> list:
    """0.9.20: нормализация agents[] из cfg (<=5 слотов). Никогда не бросает."""
    raw = (cfg or {}).get("agents") if isinstance(cfg, dict) else None
    if isinstance(raw, str):
        try:
            import json as _json
            raw = _json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = []
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for i, it in enumerate(list(raw)[:_AGENTS_MAX_0920]):
        if not isinstance(it, dict):
            continue
        out.append({
            "name": str(it.get("name") or "").strip()[:64]
                    or _AGENTS_DEFAULT_NAMES_0920[i],
            "model": str(it.get("model") or "").strip(),
            "context_usage_percent": _int_in_0920(
                it.get("context_usage_percent"), 50, 100, 95),
            "controlled_restart_threshold": _int_in_0920(
                it.get("controlled_restart_threshold"), 50, 100, 80),
            "completion_max_tokens": _int_in_0920(
                it.get("completion_max_tokens"), 256, 1000000, 1000000),
            "min_tool_calls_for_controlled_restart": _int_in_0920(
                it.get("min_tool_calls_for_controlled_restart"), 1, 50, 3),
            "enabled": bool(it.get("enabled", True)),
        })
    return out


def _extra_team_0920(cfg) -> dict:
    """0.9.20: доп. команда 3..5 агентов; 0.9.20 fix5: СВОБОДНОЕ назначение ролей. Никогда не бросает."""
    raw = (cfg or {}).get("extra_team") if isinstance(cfg, dict) else None
    if isinstance(raw, str):
        try:
            import json as _json
            raw = _json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    members = []
    for it in (raw.get("members") or [])[:5]:
        if not isinstance(it, dict):
            continue
        role = str(it.get("role") or "").strip().lower()
        if role not in _EXTRA_ROLES_0920:
            role = "executor"
        members.append({"name": str(it.get("name") or "").strip()[:64],
                        "role": role,
                        "model": str(it.get("model") or "").strip()})
    seen = {"coordinator": 0, "reviewer": 0, "executor": 0}
    kept = []
    for m in members:
        r = m["role"]
        if seen[r] >= _EXTRA_ROLE_MAX_0920[r]:
            continue
        seen[r] += 1
        kept.append(m)
    return {"enabled": bool(raw.get("enabled", False)), "members": kept}


def _m2_max_parallel(level):
    """max_parallel задач для уровня: 1-я компонента MODE_MAX (1/2/3).

    kg_settings импортируется толерантно (try/except -> fallback-таблица).
    """
    lv = _M2_MODE_ALIASES.get(str(level or "basic").strip().lower(), "basic")
    try:
        _v05 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v05_dev")
        if os.path.isdir(_v05) and _v05 not in sys.path:
            sys.path.insert(0, _v05)
        import kg_settings
        # 0.9.20 (HTQ 19676504): max_parallel основных = count(agents where
        # enabled), а НЕ компонента MODE_MAX уровня. level — только fallback.
        _fn = getattr(kg_settings, "max_parallel_from_agents", None)
        if callable(_fn):
            return max(1, int(_fn(getattr(kg_settings, "AGENTS", None) or [])))
        mm = getattr(kg_settings, "MODE_MAX", None) or {}
        row = mm.get(lv)
        if row:
            return max(1, int(row[0]))
    except Exception:  # noqa: BLE001
        pass
    return _M2_FALLBACK_MAX.get(lv, 1)


def _m2_queue_enabled(config, cfg=None):
    """Включён ли движок 0.6.0 (очередь + диспетчер) для этого запуска.

    `config["engine"]["queue"] is False` -> False: ветка «без очереди»
    (одиночный запуск 0.5.x, guard «агент уже работает» на месте).
    Иначе True: очередь — единственный вход (§В.1 M2).
    """
    eng = None
    if isinstance(config, dict) and isinstance(config.get("engine"), dict):
        eng = config["engine"]
    elif isinstance(cfg, dict) and isinstance(cfg.get("engine"), dict):
        eng = cfg["engine"]
    if isinstance(eng, dict) and eng.get("queue") is False:
        return False
    return True


def _m2_pending_key(task_id, tool_call_id):
    """Ключ записи в `_agent_pending`: (task_id, tool_call_id) — M2.

    task_id пустой/None -> (None, tool_call_id): старый формат 0.5.x/M1
    (одиночный запуск, гонки нет).
    """
    tid = None
    if task_id is not None and str(task_id).strip():
        tid = str(task_id).strip()
    return (tid, str(tool_call_id))


def _m2_pick_pending_key(pending, tool_call_id, task_id=None):
    """Выбрать ключ записи в `_agent_pending`. Возврат: key | None.

    task_id задан -> ТОЧНОЕ попадание (task_id, tool_call_id) или None
                     (гонка confirm при max_parallel>1: снимается ровно нужный);
    task_id=None  -> единственный pending с этим tool_call_id (старый UI);
                     если таких несколько — самый ранний (dict сохраняет
                     порядок вставки -> детерминированно).
    Поддерживаются и ключи старого формата (просто tool_call_id).
    """
    if not isinstance(pending, dict):
        return None
    tcid = str(tool_call_id)
    if task_id is not None and str(task_id).strip():
        tid = str(task_id).strip()
        for k in ((tid, tcid), (tid, tool_call_id)):
            if k in pending:
                return k
        return None
    for k in pending:
        if isinstance(k, tuple) and len(k) == 2 and str(k[1]) == tcid:
            return k
    if tool_call_id in pending:
        return tool_call_id
    if tcid in pending:
        return tcid
    return None



def _kglo_import():
    """0.6.1 (079a96cf Б.1.2): kg_level_opts из v05_dev (нормализация level_opts)."""
    _v05 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v05_dev")
    if os.path.isdir(_v05) and _v05 not in sys.path:
        sys.path.insert(0, _v05)
    import kg_level_opts
    return kg_level_opts

class AgentApiMixin:
    """Mixin для JsApi: методы агента (agent_start, agent_poll, agent_stop и т.д.)."""

    def _init_agent_state(self):
        """Инициализация состояния агента (вызывается из JsApi.__init__)."""
        self._agent_worker = None
        self._agent_events = queue.Queue()
        self._agent_stop = threading.Event()
        self._agent_store = None
        self._agent_session_id = None
        self._agent_confirm_queue = queue.Queue()
        # v0.3.4 (99446aca): tool_call_id -> {event, allow, decision, name, args,
        # deadline}. Раньше колбэк делал get() без таймаута: поток забирал
        # собственный запрос (без ключа allow) и возвращал False, а ответ
        # пользователя оставался в очереди и читался как ответ для СЛЕДУЮЩЕГО
        # инструмента. Плюс кнопка в UI «протухала». Теперь: сопоставление по
        # tool_call_id + идемпотентный ответ + TTL.
        # M2 (0.6.0): ключ -> (task_id, tool_call_id) — гонка confirm при
        # max_parallel>1 (спека §Б.1.2 п.3); старый формат (просто
        # tool_call_id) тоже читается (_m2_pick_pending_key).
        self._agent_pending = {}
        self._agent_pending_lock = threading.Lock()
        self._agent_running = False
        self._agent_error = None
        # M1 (0.6.0): задача очереди, бюджет S4 и объект очереди (для finish при сбое)
        self._agent_task_id = None
        self._agent_budget = None
        self._agent_queue = None
        # M2 (0.6.0): ленивый синглтон диспетчера + его лок (один на процесс)
        self._agent_dispatcher = None
        self._agent_dispatcher_lock = threading.Lock()
        self._agent_max_parallel = 1
        self._store_pool = None                     # M4 (0.8.0): ThreadStorePool
        # 0.9.3 (47aa6c4c): MCP-ферма мостов (ленивая; None = MCP не стартовал)
        self._mcp_bridge_started = False

    # ---------------------------------------------------------------------- #
    # 0.9.3 (47aa6c4c): MCP-методы (экран расширений). ВСЁ в try/except:
    # нет пакета/моста -> поведение 0.9.2 (нулевая регрессия).
    # ---------------------------------------------------------------------- #
    def _mcp_events_forward(self, etype, payload):
        """События моста -> очередь UI (poll 250 мс рендерит их в ленту).
        mcp_tools_changed дополнительно запускает пересборку schemas/callables
        всех живых AgentLoop (Q-A)."""
        try:
            if str(etype or "") == "mcp_tools_changed":
                self._mcp_rebuild_loops()
        except Exception:  # noqa: BLE001
            pass
        try:
            ev = dict(payload or {})
            ev["type"] = str(etype or "")
            self._agent_events.put(ev)
        except Exception:  # noqa: BLE001
            pass

    def _mcp_init_bridge(self, force=False):
        """Инициализация MCP-моста из config ('mcp' секция). Idempotent; None при
        пустой секции. События моста (mcp_server_status/mcp_tools_changed/
        mcp_tool_filtered) идут в _agent_events -> UI-лента."""
        if not force and getattr(self, "_mcp_bridge_started", False):
            return None
        try:
            from hive_agent.mcp import bridge as mcp_bridge
            sec = ((getattr(self, "svc", None) and self.svc.cfg) or {}).get("mcp") or {}
            servers = (sec or {}).get("servers") or []
            if not servers:
                return None
            b = mcp_bridge.init_bridge(
                sec, on_event=self._mcp_events_forward, on_log=None)
            self._mcp_bridge_started = True
            # Q-A: пересборка живых AgentLoop по tools/list сервера
            try:
                b.on_tools_changed_hook = self._mcp_rebuild_loops
            except Exception:  # noqa: BLE001
                pass
            return b
        except Exception:  # noqa: BLE001
            return None

    def _mcp_rebuild_loops(self, *a, **k):
        """mcp_tools_changed: ВСЕ живые AgentLoop пересобирают schemas/callables."""
        try:
            from hive_agent.agent_loop import _all_live_loops
            for loop in _all_live_loops():
                try:
                    loop.reload_mcp()
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _mcp_servers_view(self):
        """[{name,status,tools,hidden,command,last_error,attempt,enabled}]
        для agent_settings().mcp_servers — экран расширений UI.
        Лениво инициализирует мост (once per process): статусы видны в UI
        сразу после запуска приложения, не только после agent_start."""
        try:
            self._mcp_init_bridge()
        except Exception:  # noqa: BLE001
            pass
        try:
            from hive_agent.mcp import bridge as _mcp_bridge
            return _mcp_bridge.servers_view()
        except Exception:  # noqa: BLE001
            return []

    def mcp_restart(self, name):
        """A7: «Перезапустить» MCP-сервер (сброс счётчика попыток backoff)."""
        try:
            from hive_agent.mcp import bridge as _mcp_bridge
            return _mcp_bridge.restart(str(name or ""))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    def mcp_set_enabled(self, name, enabled=True):
        """A7: вкл/выкл MCP-сервер (enabled в config.json + reload моста).
        0.9.3 key_gemma: состояние персистится в config.json (APPI в UI была бы
        потеряна при перезапуске приложения — гигиена P0)."""
        res = {"ok": False}
        try:
            from hive_agent.mcp import bridge as _mcp_bridge
            res = _mcp_bridge.set_enabled(str(name or ""), bool(enabled))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        # персист в config.json (тихая неудача не ломает UI)
        try:
            if res.get("ok"):
                cfg = getattr(self, "svc", None) and self.svc.cfg
                if isinstance(cfg, dict):
                    sec = cfg.setdefault("mcp", {"servers": []})
                    for s in (sec.get("servers") or []):
                        if s.get("name") == str(name or ""):
                            s["enabled"] = bool(enabled)
                    import api_core
                    api_core.save_config(cfg)
        except Exception:  # noqa: BLE001
            pass
        return res

    def agent_settings(self):
        """Настройки агента для UI (модель, workdirs, max_steps, rag)."""
        if not HAVE_AGENT:
            return {"have_agent": False, "import_error": AGENT_IMPORT_ERROR}
        cfg = self.svc.cfg
        agent_cfg = cfg.get("agent", {}) or {}
        return {
            "have_agent": True,
            "model": agent_cfg.get("model", "qwen3.8-flash-df"),
            "workdirs": agent_cfg.get("workdirs", []),
            "max_steps": agent_cfg.get("max_steps", 20),
            "max_tokens": agent_cfg.get("max_tokens", 4096),
            "max_context_tokens": agent_cfg.get("max_context_tokens", 450000),
            "rag_enabled": agent_cfg.get("rag_enabled", True),
            "rag_top_k": agent_cfg.get("rag_top_k", 5),
            "rerank": agent_cfg.get("rerank_enabled", False),
            #0.7.1(HR85a31beb N6): переопределения RAG (пусто = не задано).
            "rag_model": agent_cfg.get("rag_model", ""),
            "rerank_model": agent_cfg.get("rerank_model", ""),
            "rag_api_base": agent_cfg.get("rag_api_base", ""),
            # 0.9.3 (47aa6c4c, A2 п.7): MCP-серверы для экрана расширений
            # (внутри существующего экрана инструментов; отдельной вкладки «MCP» нет).
            "mcp_servers": self._mcp_servers_view(),
            # 0.9.3 (47aa6c4c, вариант B): активный навык (селект в настройках)
            "skill": agent_cfg.get("skill", ""),
        }

    def agent_pick_workdirs(self):
        """Диалог выбора каталогов (pywebview) -> список путей."""
        try:
            import webview
            win = webview.windows[0] if webview.windows else None
            if win is None:
                return {"ok": False, "paths": []}
            res = win.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=True,
                directory="")
            if res:
                return {"ok": True, "paths": list(res)}
        except Exception as e:
            return {"ok": False, "paths": [], "message": str(e)}
        return {"ok": True, "paths": []}

    def _make_queue(self, config=None):
        """Queue(db) из v05_dev/kg_queue.py (M1). Бросает ImportError, если слоя нет.

        0.9.6 NEW-T15 (key_alfa #1905): дефолт БД = db.path из config
        (зеркало _m1_make_queue из agent_tab), НЕ хардкод anchor/hive.db.
        Приоритет: queue_db -> db.path -> legacy -> self._app_db_path().
        """
        _v05 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v05_dev")
        if os.path.isdir(_v05) and _v05 not in sys.path:
            sys.path.insert(0, _v05)
        import kg_queue
        cfg = config if isinstance(config, dict) else {}
        db_path = str(cfg.get("queue_db") or "").strip()
        if not db_path:
            db = cfg.get("db")
            if isinstance(db, dict) and str(db.get("path") or "").strip():
                db_path = db.get("path")
            else:
                legacy = (cfg.get("agent") or {}).get("sqlite_path", "")
                db_path = str(legacy or "").strip()
        if not db_path:
            try:
                db_path = self._app_db_path()
            except Exception:  # noqa: BLE001
                db_path = os.path.join(_m1_anchor_dir(), "hive.db")
        elif not os.path.isabs(db_path):
            db_path = os.path.join(_m1_anchor_dir(), db_path)
        return kg_queue.Queue(db_path)

    # ---------------------------------------------------------------------- #
    # M2 (0.6.0): диспетчер — ленивый синглтон (один на процесс)
    # ---------------------------------------------------------------------- #
    def _get_dispatcher(self, config=None, level=None):
        """Ленивый синглтон диспетчера M2. Возврат: (dispatcher|None, message|None).

        Создаётся при первом agent_start (без task_id), живёт в
        `self._agent_dispatcher`. Импорт `kg_dispatcher` — ТОЛЕРАНТНЫЙ:
        ImportError -> (None, "движок 0.7.0 недоступен: ..."), UI не падает.
        ОДИН общий Store на процесс (`self._agent_store`) — новые Store не
        создаются (§А.4 контракта: M4 per-thread Store ещё не сделана).
        """
        with self._agent_dispatcher_lock:
            if self._agent_dispatcher is not None:
                return self._agent_dispatcher, None
            try:
                _v05 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v05_dev")
                if os.path.isdir(_v05) and _v05 not in sys.path:
                    sys.path.insert(0, _v05)
                import kg_dispatcher
            except Exception as e:  # noqa: BLE001
                return None, "движок 0.7.0 недоступен: %s: %s" % (type(e).__name__, e)
            try:
                _kg_cfg = dict(config or {})
                # 0.9.6 NEW-T15 (key_alfa #1905): очередь = БД задач (db.path).
                _kg_cfg.setdefault("queue_db", self._app_db_path())
                queue_obj = self._make_queue(_kg_cfg)
            except Exception as e:  # noqa: BLE001
                return None, "очередь недоступна: %s: %s" % (type(e).__name__, e)
            store = self._agent_store
            if store is None:
                try:
                    db_path = self._app_db_path()   # NEW-T15b (key_alfa #1905)
                    store = Store(db_path)
                    self._agent_store = store
                except Exception as e:  # noqa: BLE001
                    return None, "Store недоступен: %s: %s" % (type(e).__name__, e)
            lv = _M2_MODE_ALIASES.get(str(level or "basic").strip().lower(), "basic")
            mp = _m2_max_parallel(lv)
            try:      # ka_g30_cfg (key_alfa rest#17): см. agent_tab.py
                _src30 = (getattr(self.svc, "cfg", None)
                          or (config if isinstance(config, dict) else None) or {})
                _cfg30 = AgentConfig.from_dict(dict(_src30))
                # 0.9.14 п.А: канал к человеку для задач из очереди (legacy-путь M2).
                # Динамические атрибуты dataclass — replace() в _task_cfg их копирует
                # из self.cfg (фикс 0.9.14 в kg_dispatcher.py).
                _cfg30.human_prompt = getattr(self, "human_prompt", None)
                _cfg30.cred_write = getattr(self, "cred_write", None)
                disp = kg_dispatcher.Dispatcher(
                    queue=queue_obj,
                    cfg=_cfg30,
                    store=store,
                    api_factory=self._make_agent_api_client,
                    max_parallel=mp,
                    worker_id=_worker_id(),
                    lease_sec=_lease_sec(config or {}),
                    level=lv,
                )
                disp.start()
            except Exception as e:  # noqa: BLE001
                return None, "диспетчер не создан: %s: %s" % (type(e).__name__, e)
            self._agent_dispatcher = disp
            self._agent_max_parallel = mp
            return disp, None

    def _sync_max_parallel(self, disp, level):
        """Синхронизировать max_parallel синглтона с уровнем S7 (best-effort).

        Синглтон создаётся один раз; если уровень сменился (basic->high),
        пытаемся обновить `max_parallel` у живого диспетчера. Если поле
        недоступно — не падаем (уровень применится со следующего запуска).
        """
        mp = _m2_max_parallel(level)
        # 0.9.19 FIX-6 (SPEC §6, P6 root-2): hard-set, не best-effort.
        # Если движок стартовал ДО смены уровня (basic->high), max_parallel
        # мог остаться 1. Теперь всегда форсируем + log в UI-ленту.
        changed = False
        try:
            cur = getattr(disp, "max_parallel", None)
            if cur is None or int(cur) != int(mp):
                setattr(disp, "max_parallel", mp)
                changed = True
        except Exception:  # noqa: BLE001
            pass
        self._agent_max_parallel = mp
        if changed:
            try:
                self._agent_events.put({"type": "info", "task_id": None,
                                       "text": "0.9.19 FIX-6: max_parallel -> %d (%s)" % (mp, level)})
            except Exception:  # noqa: BLE001
                pass
        return mp

    # ---------------------------------------------------------------------- #
    # M2: confirm-колбэк с ключом (task_id, tool_call_id)
    # ---------------------------------------------------------------------- #
    def _make_confirm_cb(self, task_id=None):
        """Блокирующий confirm-колбэк для AgentLoop (ждёт ответ по СВОЕМУ ключу).

        M2: ключ записи в `_agent_pending` = (task_id, tool_call_id) — при
        max_parallel>1 два потока могут выдать ОДИНАКОВЫЙ tool_call_id, и
        старый ключ «просто tool_call_id» снимал бы чужое подтверждение.
        TTL и идемпотентность сохранены (v0.3.4 / 99446aca).
        """
        tid = None
        if task_id is not None and str(task_id).strip():
            tid = str(task_id).strip()

        def confirm_cb(tool_call_id, name, args):
            try:
                timeout = max(0, int(((getattr(self, "svc", None) and (self.svc.cfg or {})) or {}).get("agent", {})
                                     .get("confirm_timeout_sec", 120)))
            except (TypeError, ValueError, AttributeError):
                timeout = 120
            # 0.9.3 (47aa6c4c, A4/Q3): для mcp:* — отдельный TTL mcp_confirm_timeout_sec
            # (дефолт 120 с); истечение = deny (return False ниже).
            if str(name or "").startswith("mcp:"):
                try:
                    _mcp_cfg = ((getattr(self, "svc", None) and (self.svc.cfg or {})) or {}).get("mcp", {}) or {}
                    timeout = max(0, int(_mcp_cfg.get("mcp_confirm_timeout_sec", 120)))
                except (TypeError, ValueError, AttributeError):
                    timeout = 120
            key = _m2_pending_key(tid, tool_call_id)
            with self._agent_pending_lock:
                rec = self._agent_pending.get(key)
                fresh = rec is None
                if fresh:
                    rec = {"event": threading.Event(), "allow": False,
                           "decision": None, "name": name, "args": args,
                           "task_id": tid, "tool_call_id": tool_call_id,
                           "deadline": (time.time() + timeout) if timeout > 0 else None}
                    self._agent_pending[key] = rec
            if fresh:
                self._agent_events.put({"type": "tool_confirm_timer",
                                        "tool_call_id": tool_call_id,
                                        "task_id": tid,
                                        "timeout_sec": timeout})
            while True:
                if rec["event"].wait(0.25):
                    break
                if self._agent_stop.is_set():
                    break
                if rec["deadline"] is not None and time.time() > rec["deadline"]:
                    with self._agent_pending_lock:
                        self._agent_pending.pop(key, None)
                    self._agent_events.put({"type": "tool_confirm_expired",
                                            "tool_call_id": tool_call_id,
                                            "task_id": tid, "name": name,
                                            "timeout_sec": timeout})
                    return False
            with self._agent_pending_lock:
                self._agent_pending.pop(key, None)
            return bool(rec["allow"])

        return confirm_cb

    # ---------------------------------------------------------------------- #
    # M2: запуск агента
    # ---------------------------------------------------------------------- #
    def agent_start(self, model, workdirs, task, config, task_id=None):
        """Запуск агента. Возврат: {ok, task_id, session_id, max_parallel, queued}.

        M2 (0.6.0) — три ветки:
          1) `config["engine"]["queue"] is False` -> «без очереди» (одиночный
             запуск 0.5.x): поведение M1/0.5.x побайтово, guard «агент уже
             работает» НА МЕСТЕ (регресс test_backcompat_053.py);
          2) `task_id` передан (аргументом или config["task_id"]) -> путь M1:
             `claim_task` / `claim_next` (совместимость с UI 0.6.0-M1);
          3) `task_id` НЕ передан -> **очередь как единственный вход**:
             `dispatcher.submit(...)` -> `{ok, task_id, session_id: None,
             max_parallel, queued: True}`. Guard «агент уже работает» СНЯТ:
             второй/третий запуск ставятся в очередь и идут параллельно
             (до `max_parallel` = 1/2/3 из S7).
        """
        if not HAVE_AGENT:
            return {"ok": False, "message": "пакет hive_agent не найден: " + AGENT_IMPORT_ERROR}
        config = dict(config or {})
        cfg_all = getattr(self.svc, "cfg", None) or {}

        # --- ветка 1: «без очереди» (одиночный 0.5.x) ---------------------- #
        if not _m2_queue_enabled(config, cfg_all):
            return self._agent_start_legacy(model, workdirs, task, config, task_id,
                                            guard=True, allow_claim=True)

        if not workdirs:
            return {"ok": False, "message": "добавьте хотя бы один каталог"}

        level = _m2_level_of(config, cfg_all)

        # --- ветка 2: task_id передан -> путь M1 (claim_task/claim_next) --- #
        if _has_task_id(config, task_id):
            return self._agent_start_legacy(model, workdirs, task, config, task_id,
                                            guard=False, allow_claim=True)

        # --- ветка 3: M2 — очередь как единственный вход ------------------- #
        if not (task or "").strip():
            return {"ok": False, "message": "введите задачу"}
        disp, dmsg = self._get_dispatcher(config, level)
        if disp is None:
            return {"ok": False, "message": dmsg or "движок 0.7.0 недоступен"}
        if self._agent_dispatcher is None:               # M2-FIX FIX-2: 1 объект на процесс
            self._agent_dispatcher = disp
        mp = self._sync_max_parallel(disp, level)
        try:
            kw = {"title": (task or "")[:80], "prompt": task, "level": level}
            # 0.6.1 (079a96cf P1): UI кладёт config["level_opts"] (канон Б.1.0).
            # model/workdirs из UI СВОРАЧИВАЮТСЯ ВНУТРЬ level_opts: Dispatcher.submit
            # их НЕ принимает (0.6.1: title/prompt/level/priority/level_opts/
            # max_cost_rub/max_minutes/role/logic) — модель и каталоги применяет
            # движок из opts (_model_of/_task_cfg/create_session).
            lo = None
            try:
                lo = _kglo_import().norm_level_opts(level, config.get("level_opts"))
            except Exception:  # noqa: BLE001
                lo = None
            cfg_model = str((model if model else config.get("model")) or "").strip()
            cfg_wd = [str(x).strip() for x in ((workdirs if workdirs else config.get("workdirs")) or [])
                      if str(x).strip()]
            if cfg_model or cfg_wd:
                if not isinstance(lo, dict):
                    lo = {}
                models = dict(lo.get("models") or {})
                if cfg_model and not models.get("agent"):
                    models["agent"] = cfg_model
                lo["models"] = models
                if cfg_wd and not (lo.get("workdirs") or []):
                    lo["workdirs"] = cfg_wd
            if lo:
                try:
                    lo = _kglo_import().norm_level_opts(level, lo)
                except Exception:  # noqa: BLE001
                    pass
                kw["level_opts"] = lo
            if config.get("role"):
                kw["role"] = str(config["role"])
            if config.get("logic"):
                kw["logic"] = str(config["logic"])
            if config.get("priority") is not None:
                kw["priority"] = int(config["priority"])
            if config.get("max_cost_rub") is not None:
                kw["max_cost_rub"] = config["max_cost_rub"]
            if config.get("max_minutes") is not None:
                kw["max_minutes"] = config["max_minutes"]
            tid = disp.submit(**kw)
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "message": "не удалось поставить задачу в очередь: %s: %s"
                               % (type(e).__name__, e)}
        n_active = 0
        try:
            n_active = int(disp.running_count())
        except Exception:  # noqa: BLE001
            n_active = 0
        return {"ok": True, "task_id": tid, "session_id": None,
                "max_parallel": mp, "queued": True, "n_active": n_active,
                "level": level, "level_opts_used": lo}

    def _agent_start_legacy(self, model, workdirs, task, config, task_id=None,
                            guard=True, allow_claim=True):
        """M1/0.5.x-путь запуска: свой поток + AgentLoop (без диспетчера).

        guard=True  -> ветка «без очереди»: отказ «агент уже работает» на месте;
        guard=False -> путь с явным task_id (совместимость с UI 0.6.0-M1).
        """
        if guard and self._agent_running:
            return {"ok": False, "message": "агент уже работает, нажмите Stop"}
        if not workdirs:
            return {"ok": False, "message": "добавьте хотя бы один каталог"}

        # --- M1: вход через очередь (только если task_id передан) ----------- #
        config = dict(config or {})
        queue_obj = None
        queue_row = None
        if allow_claim and _has_task_id(config, task_id):
            try:
                # 0.9.6 NEW-T15: очередь при task_id = та же БД (db.path).
                config.setdefault("queue_db", self._app_db_path())
                queue_obj = self._make_queue(config)
            except Exception as e:  # noqa: BLE001
                return {"ok": False,
                        "message": "очередь недоступна: %s: %s" % (type(e).__name__, e)}
            queue_row, q_msg = _resolve_queue_entry(
                config, task_id, queue_obj,
                worker_id=_worker_id(), lease_sec=_lease_sec(config))
            if q_msg:
                return {"ok": False, "message": q_msg}
            if queue_row is not None:
                config["task_id"] = str(queue_row.get("id"))
                self._agent_task_id = config["task_id"]
                if not (task or "").strip():
                    task = str(queue_row.get("prompt") or "")
        self._agent_queue = queue_obj

        if not task or not task.strip():
            return {"ok": False, "message": "введите задачу"}

        try:
            # Собрать AgentConfig
            cfg_dict = self.svc.cfg
            agent_cfg = AgentConfig.from_dict(
                cfg_dict,
                model=model or cfg_dict.get("agent", {}).get("model", "qwen3.8-flash-df"),
                workdirs=workdirs
            )
            # Переопределить из config (UI)
            agent_cfg.max_steps = int(config.get("max_steps", 20))
            agent_cfg.max_tokens = int(config.get("max_tokens", 4096))
            # v0.4.4 (646a286d)
            agent_cfg.max_context_tokens = int(
                config.get("max_context_tokens", 450000) or 0)
            agent_cfg.rag_enabled = bool(config.get("rag_enabled", True))
            agent_cfg.rag_top_k = int(config.get("rag_top_k", 5))
            agent_cfg.rerank_enabled = bool(config.get("rerank", False))
            # 0.9.14 п.А: канал к человеку (await_human/credential_setup) для
            # одиночного запуска 0.5.x. Без провайдера await_human честно
            # отказывается (no_human_channel) — fail-closed.
            agent_cfg.human_prompt = getattr(self, "human_prompt", None)
            agent_cfg.cred_write = getattr(self, "cred_write", None)

            # Store (sqlite) — ОДИН общий на процесс (M2 §А.4)
            db_path = self._app_db_path()   # NEW-T15b/T15 (key_alfa #1905)
            self._agent_store = Store(db_path)

            # Session
            self._agent_session_id = self._agent_store.create_session(
                model=agent_cfg.model,
                task=task,
                workdirs=workdirs,
                max_steps=agent_cfg.max_steps,
                config_json=config
            )

            # API-клиент (для AgentLoop)
            api_client = self._make_agent_api_client(agent_cfg)

            # Confirm-колбэк (блокирующий, ждёт ответа из UI)
            confirm_cb = self._make_confirm_cb(config.get("task_id"))

            # v0.5.0 S4 (199251a8): бюджет задачи. Если запуск идёт из
            # task_queue (очередь v0.5.0) — создаём S4Budget; иначе None
            # (одиночный запуск без бюджета = поведение 0.4.4).
            # M1 (0.6.0): task_id приходит из очереди (claim) или из
            # config["task_id"]; без task_id — budget=None (путь 0.5.x).
            self._agent_task_id = None
            self._agent_budget = None
            try:
                # модули S4 (bravo) лежат в каталоге бэкэнда v05_dev рядом с
                # агентским пакетом; добавляем его в sys.path аддитивно.
                _v05 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v05_dev")
                if os.path.isdir(_v05) and _v05 not in sys.path:
                    sys.path.insert(0, _v05)
                import s4_budget
                _tid = config.get("task_id")  # UI передаёт id задачи
                if _tid:
                    self._agent_task_id = str(_tid)
                    self._agent_budget = s4_budget.make_from_store(
                        self._agent_store, str(_tid), self._agent_session_id)
            except Exception:
                self._agent_task_id = None
                self._agent_budget = None

            # AgentLoop
            self._agent_stop.clear()
            self._agent_error = None
            loop = AgentLoop(
                cfg=agent_cfg,
                api=api_client,
                store=self._agent_store,
                events=self._agent_events,
                stop=self._agent_stop,
                confirm_cb=confirm_cb,
                task_id=self._agent_task_id,   # v0.5.0 S4: из task_queue
                budget=self._agent_budget      # S4Budget или None
            )

            # Поток
            self._agent_running = True
            self._agent_worker = threading.Thread(
                target=self._agent_worker_func,
                args=(loop, task, self._agent_session_id),
                daemon=True
            )
            self._agent_worker.start()

            # M1: возврат {ok, session_id, task_id} (старое поле session_id сохранено)
            # M2: добавлены max_parallel / queued (аддитивно)
            return {"ok": True, "session_id": self._agent_session_id,
                    "task_id": self._agent_task_id,
                    "max_parallel": self._agent_max_parallel,
                    "queued": False}

        except Exception as e:
            traceback.print_exc()
            # M1: если задача уже была взята из очереди — не оставляем её
            # «in_progress навсегда»: технический финал через finish().
            _claimed = config.get("task_id")
            if _claimed and self._agent_queue is not None:
                try:
                    self._agent_queue.finish(int(_claimed), "failed",
                                             error="agent_start: %s" % e)
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": False, "message": "ошибка запуска агента: %s" % str(e)}

    def _make_agent_api_client(self, agent_cfg):
        """Создать API-клиент для AgentLoop (requests-like интерфейс)."""
        import requests

        class AgentApiClient:
            def __init__(self, base_url, token):
                self.base_url = base_url.rstrip("/")
                self.token = token

            def post(self, path, json=None, timeout=None):
                url = self.base_url + path
                headers = {"Content-Type": "application/json"}
                if self.token:
                    headers["Authorization"] = f"Bearer {self.token}"
                return requests.post(url, json=json, headers=headers, timeout=timeout)

        return AgentApiClient(agent_cfg.api_base, agent_cfg.api_token)

    def _agent_worker_func(self, loop, task, session_id):
        """Поток агента: run + drain events."""
        try:
            loop.run(task, session_id)
        except Exception as e:
            self._agent_error = str(e)
            traceback.print_exc()
        finally:
            self._agent_running = False

    # ---------------------------------------------------------------------- #
    # M2: поллинг (агрегат диспетчера + старые ключи 0.5.x)
    # ---------------------------------------------------------------------- #
    def agent_poll(self, task_id=None, since_id=0):
        """Дренаж событий агента (паттерн chat_poll).

        M2: если диспетчер поднят — события берутся из `dispatcher.poll(
        task_id=, since_id=)` (каждое с `task_id`, курсор `since_id` без
        потерь/дублей). СТАРЫЕ ключи (`events/running/status/usage/error`)
        сохранены — UI 0.5.x продолжает работать. При недоступном диспетчере
        работает прежний путь M1 (дренаж `self._agent_events`).
        """
        events = []
        d_poll = {}
        disp = self._agent_dispatcher
        if disp is not None:
            try:
                d_poll = disp.poll(task_id=task_id, since_id=since_id) or {}
            except Exception as e:  # noqa: BLE001
                d_poll = {"error": "%s: %s" % (type(e).__name__, e)}
            for ev in (d_poll.get("events") or []):
                if isinstance(ev, dict):
                    ev = dict(ev)
                    if ev.get("task_id") is None and task_id is not None:
                        ev["task_id"] = task_id
                    events.append(ev)

        # локальная очередь (одиночный запуск 0.5.x / путь M1) — старый путь
        while not self._agent_events.empty():
            try:
                ev = self._agent_events.get_nowait()
            except queue.Empty:
                break
            if isinstance(ev, dict) and ev.get("task_id") is None and self._agent_task_id:
                ev = dict(ev)
                ev["task_id"] = self._agent_task_id
            events.append(ev)

        n_active = 0
        if disp is not None:
            try:
                n_active = int(disp.running_count())
            except Exception:  # noqa: BLE001
                n_active = 0
        running = bool(self._agent_running or n_active > 0)

        status = "idle"
        if running:
            status = "running"
        elif self._agent_error:
            status = "error"

        usage = {}
        if self._agent_store and self._agent_session_id:
            try:
                usage = self._agent_store.session_usage(self._agent_session_id)
            except Exception:
                pass

        tasks = d_poll.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        # 0.6.1 (Б.2.4): tasks[] += steps_used/tokens_used/role/logic
        # (источник v_task_usage_board; v3-схема -> тихо без обогащения)
        if tasks:
            try:
                urows = {}
                for r in self._task_rows061(limit=500):
                    try:
                        urows[int(r.get("id", 0) or 0)] = r
                    except (TypeError, ValueError):
                        continue
                for t in tasks:
                    if not isinstance(t, dict):
                        continue
                    try:
                        k = int(t.get("task_id", 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    u = urows.get(k)
                    if u is not None:
                        t.setdefault("steps_used", u.get("steps_used", 0))
                        t.setdefault("tokens_used", u.get("tokens_used", 0))
                        t.setdefault("role", u.get("role"))
                        t.setdefault("logic", u.get("logic"))
            except Exception:  # noqa: BLE001
                pass
        max_parallel = d_poll.get("max_parallel")
        if max_parallel is None:
            max_parallel = self._agent_max_parallel
        err = self._agent_error or d_poll.get("error")

        return {
            # --- старые ключи (UI 0.5.x) — НЕ удалять ---------------------- #
            "events": events,
            "running": running,
            "status": status,
            "usage": usage,
            "error": err,
            # --- M2 (аддитивно) ------------------------------------------- #
            "tasks": tasks,
            "max_parallel": max_parallel,
            "n_active": n_active,
            "since_id": d_poll.get("since_id", since_id),
            "next_since_id": d_poll.get("next_since_id", since_id),  # ka_g29_cursor
            "task_id": task_id,
        }

    # ---------------------------------------------------------------------- #
    # M2: остановка (все / одна задача)
    # ---------------------------------------------------------------------- #
    def agent_stop(self, task_id=None):
        """Остановить агента.

        `task_id is None` -> остановить ВСЕ (backward-compat 0.5.x: поднять
        `self._agent_stop` + отменить все активные задачи диспетчера);
        `task_id` задан   -> отменить ТОЛЬКО эту задачу (`dispatcher.cancel`).
        Возврат: `{ok, canceled: [task_id, ...]}`.
        """
        canceled = []
        disp = self._agent_dispatcher
        if task_id is None:
            self._agent_stop.set()
            if disp is not None:
                try:
                    snap = disp.snapshot() or {}
                except Exception:  # noqa: BLE001
                    snap = {}
                for a in (snap.get("active") or []):
                    tid = a.get("task_id") if isinstance(a, dict) else None
                    if tid is None:
                        continue
                    try:
                        if disp.cancel(tid):
                            canceled.append(tid)
                    except Exception:  # noqa: BLE001
                        pass
            return {"ok": True, "canceled": canceled}

        if disp is None:
            return {"ok": False, "canceled": [],
                    "message": "движок 0.7.0 недоступен: диспетчер не поднят"}
        try:
            ok = bool(disp.cancel(task_id))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "canceled": [],
                    "message": "ошибка отмены задачи %s: %s: %s"
                               % (task_id, type(e).__name__, e)}
        if ok:
            canceled.append(task_id)
        return {"ok": ok, "canceled": canceled, "task_id": task_id}

    def agent_tasks(self):
        """M2: снимок диспетчера для карточек UI (M5). -> snapshot() | {}."""
        disp = self._agent_dispatcher
        if disp is None:
            return {"running": False, "max_parallel": self._agent_max_parallel,
                    "n_active": 0, "active": [], "queued": 0,
                    "done": 0, "failed": 0, "canceled": 0,
                    "message": "движок 0.7.0 недоступен: диспетчер не поднят"}
        try:
            snap = disp.snapshot()
            if not isinstance(snap, dict):
                snap = {}
            # 0.6.1: расход (steps/tokens) + role/logic в карточках активных
            try:
                urows = {}
                for r in self._task_rows061(limit=200):
                    try:
                        urows[int(r.get("id", 0) or 0)] = r
                    except (TypeError, ValueError):
                        continue
                act = snap.get("active")
                if isinstance(act, list):
                    for a in act:
                        if not isinstance(a, dict):
                            continue
                        try:
                            k = int(a.get("task_id", 0) or 0)
                        except (TypeError, ValueError):
                            continue
                        u = urows.get(k)
                        if u is not None:
                            a.setdefault("steps_used", u.get("steps_used", 0))
                            a.setdefault("tokens_used", u.get("tokens_used", 0))
                            a.setdefault("role", u.get("role"))
                            a.setdefault("logic", u.get("logic"))
            except Exception:  # noqa: BLE001
                pass
            return snap
        except Exception as e:  # noqa: BLE001
            return {"running": False, "max_parallel": self._agent_max_parallel,
                    "n_active": 0, "active": [],
                    "error": "%s: %s" % (type(e).__name__, e)}

    # ---------------------------------------------------------------------- #
    # 0.6.1 (079a96cf Б.2.4): 15 JsApi-методов — tolerant-обёртки над
    # Queue/Dispatcher/kg_level_opts. Движок/очередь/вьюха недоступны ->
    # {"ok": False, "message": ...}; исключения наружу не летят.
    # ---------------------------------------------------------------------- #
    def _q061(self):
        """Queue 0.6.1 (v05_dev/kg_queue.py): диспетчерский или локальный."""
        try:
            d = self._agent_dispatcher
            if d is not None and getattr(d, "queue", None) is not None:
                return d.queue
        except Exception:  # noqa: BLE001
            pass
        try:
            # 0.9.6 NEW-T15: фолбэк-очередь = та же БД задач (db.path).
            return self._make_queue({"queue_db": self._app_db_path()})
        except Exception:  # noqa: BLE001
            return None

    def _task_rows061(self, status=None, limit=100, task_id=None):
        """Строки v_task_usage_board (БД v4); v3 -> fallback board()/board_v3()."""
        out = []
        q = self._q061()
        db_path = getattr(q, "db_path", "") if q is not None else ""
        if db_path:
            try:
                import sqlite3
                con = sqlite3.connect(db_path)
                con.row_factory = sqlite3.Row
                try:
                    sql = "SELECT * FROM v_task_usage_board"
                    cond, args = [], []
                    if status:
                        cond.append("status=?")
                        args.append(str(status))
                    if task_id is not None:
                        cond.append("id=?")
                        args.append(int(task_id))
                    if cond:
                        sql += " WHERE " + " AND ".join(cond)
                    sql += " ORDER BY id DESC LIMIT ?"
                    args.append(int(limit))
                    out = [dict(r) for r in con.execute(sql, args).fetchall()]
                finally:
                    con.close()
                return out
            except Exception:  # noqa: BLE001
                out = []
        try:
            if q is not None:
                b = (q.board_v3(limit) if hasattr(q, "board_v3") else q.board())
                if task_id is not None:
                    b = [r for r in (b or [])
                         if int(r.get("id", -1)) == int(task_id)]
                if status:
                    b = [r for r in (b or []) if r.get("status") == status]
                out = list(b or [])
        except Exception:  # noqa: BLE001
            out = []
        return out

    def agent_models(self):
        """0.6.1: () -> {ok, models:[{id,label,ctx}], default} (R1/R3/R4)."""
        models = []
        try:
            models = _v05_models(self) or []
        except Exception:  # noqa: BLE001
            models = []
        if not models:
            try:
                r = self.svc.list_models()
                if isinstance(r, dict) and r.get("ok"):
                    models = r.get("models") or []
            except Exception:  # noqa: BLE001
                models = []
        out = []
        for m in models:
            if isinstance(m, dict):
                mid = m.get("id") or m.get("name") or ""
                out.append({"id": mid,
                            "label": m.get("label") or mid,
                            "ctx": m.get("ctx") or m.get("context") or ""})
            elif isinstance(m, str) and m:
                out.append({"id": m, "label": m, "ctx": ""})
        default = ""
        try:
            cfg = self.svc.cfg or {}
            ag = cfg.get("agent") or {}
            default = ag.get("model") or cfg.get("chat_model", "")
        except Exception:  # noqa: BLE001
            default = ""
        # 0.9.20 (HTQ 19676504): текущие слоты агентов (таблица 5 слотов UI).
        _agents = []
        try:
            _agents = _agents_0920(self.svc.cfg or {})
        except Exception:  # noqa: BLE001
            _agents = []
        return {"ok": True, "models": out, "default": default,
                "agents": _agents}

    def agent_settings_get(self):
        """0.6.1: () -> {ok, level, level_opts, limits, prompts_yaml, warnings[]}."""
        cfg = self.svc.cfg or {}
        agent = cfg.get("agent") or {}
        engine = cfg.get("engine") or {}
        level = engine.get("level") or agent.get("level") or "basic"
        raw = agent.get("level_opts")
        warns = []
        opts = raw if isinstance(raw, dict) else {}
        if raw is not None:
            try:
                opts = _kglo_import().norm_level_opts(level, raw)
            except Exception as e:  # noqa: BLE001
                warns.append("norm: %s: %s" % (type(e).__name__, e))
        limits = {}
        for k in ("max_cost_rub", "max_minutes", "priority", "max_steps",
                  "max_tokens", "max_context_tokens",
                  # 0.9.7 F1: геттер тоже обязан возвращать новые ключи,
                  # иначе UI после перечитывания настроек покажет их пустыми.
                  "cycle_restart_percent", "cycle_restart_tokens"):
            if k in agent:
                limits[k] = agent[k]
        # 0.9.20 (HTQ 19676504): мультиагентный контракт — agents/extra_team/
        # workers_enabled (источник правды app_settings, слой cfg).
        _ag = _agents_0920(cfg)
        _et = _extra_team_0920(cfg)
        _we = bool(cfg.get("workers_enabled", False))
        return {"ok": True, "level": level, "level_opts": opts,
                "limits": limits, "prompts_yaml": agent.get("prompts_yaml"),
                "agents": _ag, "extra_team": _et,
                "workers_enabled": _we,
                "max_parallel": max(1, min(5, sum(
                    1 for a in _ag if a.get("enabled", True)))),
                "warnings": warns}

    # 0.9.20 (HTQ 19676504): + agents / extra_team / workers_enabled.
    def agent_settings_set(self, level=None, level_opts=None, limits=None,
                           prompts_yaml=None, agents=None, extra_team=None,
                           workers_enabled=None):
        """0.6.1: (level, level_opts, limits, prompts_yaml) -> {ok, level_opts,
        warnings[], config_path}. Атомарная запись config.json (agent/engine)."""
        cfg = dict(self.svc.cfg or {})
        agent = dict(cfg.get("agent") or {})
        engine = dict(cfg.get("engine") or {})
        warns = []
        lv = str(level).strip().lower() if level else ""
        lv = {"medium": "mid"}.get(lv, lv)
        if lv not in ("basic", "mid", "high"):
            lv = None
        if lv:
            engine["level"] = lv
        lo = None
        if level_opts is not None:
            try:
                lo = _kglo_import().norm_level_opts(
                    lv or (engine.get("level") or "basic"), level_opts)
            except Exception as e:  # noqa: BLE001
                warns.append("norm: %s: %s" % (type(e).__name__, e))
                lo = level_opts if isinstance(level_opts, dict) else {}
            agent["level_opts"] = lo
        if isinstance(limits, dict):
            # 0.9.7 F1 (d7152571, жалоба 1 «лимит не сохраняется»): сохраняем ВСЕ
            # UI-ключи limits, а не только max_cost_rub/max_minutes (раньше
            # max_steps/max_tokens/max_context_tokens/cycle_restart_* молча
            # выбрасывались -> правка лимитов в настройках = no-op).
            _INT_KEYS = ("max_minutes", "max_steps", "max_tokens",
                         "max_context_tokens", "cycle_restart_percent",
                         "cycle_restart_tokens")
            _FLOAT_KEYS = ("max_cost_rub",)
            # 0.9.7 F1b: границы как в kg_settings.set_limits и в html (min/max),
            # чтобы прямой вызов API не мог записать 0% или 555%.
            _RANGES = {"cycle_restart_percent": (1, 99),
                       "cycle_restart_tokens": (0, 2000000),
                       "max_steps": (1, 500),
                       # 0.9.19 FIX-0 (SPEC §0, P0): 262144 -> 1000000 —
                       # тот же потолок, что в kg_settings.set_limits и UI
                       # (стык FIX-0; человек просил 1 000 000).
                       "max_tokens": (256, 1000000),
                       "max_context_tokens": (16384, 2000000),
                       "max_minutes": (1, 100000),
                       "max_cost_rub": (0.01, 100000000)}
            for k in _INT_KEYS + _FLOAT_KEYS:
                if k not in limits:
                    continue
                v = limits[k]
                if v in (None, ""):
                    agent.pop(k, None)      # пустое поле = сброс лимита
                    continue
                try:
                    agent[k] = (float(v) if k in _FLOAT_KEYS else int(v))
                except (TypeError, ValueError):
                    warns.append("%s: не число" % k)
                    continue
                rng = _RANGES.get(k)
                if rng and not (rng[0] <= agent[k] <= rng[1]):
                    warns.append("%s: вне диапазона %s..%s" % (k, rng[0], rng[1]))
                    agent.pop(k, None)
        if prompts_yaml is not None:
            py = str(prompts_yaml or "").strip()
            if py:
                agent["prompts_yaml"] = py
            else:
                agent.pop("prompts_yaml", None)
        cfg["agent"] = agent
        cfg["engine"] = engine
        path = None
        try:
            from api_core import save_config
            path = save_config(cfg, self.svc.cfg_path)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "config.json: %s: %s"
                    % (type(e).__name__, e),
                    "level_opts": lo if lo is not None else {}, "warnings": warns}
        self.svc.cfg = cfg
        try:
            self.svc.log("agent_settings_set: level=%s saved"
                         % (lv or engine.get("level")))
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "level_opts": agent.get("level_opts") or {},
                "warnings": warns,
                "config_path": str(path or getattr(self.svc, "cfg_path", ""))}

    def agent_queue_add(self, title, prompt, level="basic", level_opts=None,
                        priority=5, scheduled_at=None, max_cost_rub=None,
                        max_minutes=None, role=None, logic=None,
                        min_agents=None):
        """0.6.1: enqueue в Queue напрямую (п.5/п.7: планировщик).

        0.9.20 (HTQ 19676504): min_agents (1..5) ВМЕСТО level — сколько
        агентов минимум нужно на задачу. level остаётся для совместимости.
        """
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна"}
        try:
            kw = {"level": str(level or "basic"),
                  "priority": int(priority if priority is not None else 5),
                  "scheduled_at": scheduled_at or None,
                  "level_opts": level_opts if isinstance(level_opts, dict) else {},
                  "max_cost_rub": (float(max_cost_rub)
                                   if max_cost_rub not in (None, "") else None),
                  "max_minutes": (int(max_minutes)
                                  if max_minutes not in (None, "") else None)}
            if role is not None:
                kw["role"] = str(role)
            if logic is not None:
                kw["logic"] = str(logic)
            tid = int(q.enqueue(str(title or ""), str(prompt or ""), **kw))
            return {"ok": True, "task_id": tid}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "enqueue: %s: %s"
                    % (type(e).__name__, e)}

    def agent_queue_list(self, status=None, limit=100):
        """0.6.1: (status, limit) -> {ok, tasks[], counts{}} (планировщик, G8)."""
        rows = self._task_rows061(status=status, limit=limit)
        counts = {}
        for r in self._task_rows061(status=None, limit=10000):
            st = r.get("status") or "?"
            counts[st] = counts.get(st, 0) + 1
        return {"ok": True, "tasks": rows, "counts": counts}

    def agent_task_detail(self, task_id=None):
        """0.6.1: (task_id) -> {ok, task, usage, questions[], close_request}."""
        try:
            tid = int(task_id)
        except (TypeError, ValueError):
            return {"ok": False, "message": "task_id должен быть числом",
                    "task": {}, "usage": {}, "questions": [],
                    "close_request": {}}
        rows = self._task_rows061(task_id=tid, limit=1)
        task = rows[0] if rows else None
        q = self._q061()
        questions, close_request = [], {}
        if q is not None:
            try:
                questions = [x for x in (q.pending_questions() or [])
                             if int(x.get("task_id", -1)) == tid]
            except Exception:  # noqa: BLE001
                questions = []
            try:
                h = q.history(tid, limit=50) or []
                for ev in reversed(h):
                    if isinstance(ev, dict) and (
                            "close" in str(ev.get("kind") or "")
                            or "close" in str(ev.get("name") or "")):
                        close_request = ev
                        break
            except Exception:  # noqa: BLE001
                close_request = {}
        usage = self.agent_usage(tid)
        return {"ok": True, "task": task or {}, "usage": usage,
                "questions": questions, "close_request": close_request,
                "message": None if task else "задача не найдена"}

    def agent_task_history(self, task_id=None, limit=200):
        """0.6.1: (task_id, limit=200) -> {ok, events[]} (п.5)."""
        try:
            tid = int(task_id)
        except (TypeError, ValueError):
            return {"ok": False, "message": "task_id должен быть числом",
                    "events": []}
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна", "events": []}
        try:
            return {"ok": True, "events": q.history(tid, limit=int(limit or 200)) or []}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "history: %s" % e, "events": []}

    def agent_questions(self):
        """0.6.1: () -> {ok, questions[]} (все ожидающие ответа человека)."""
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна", "questions": []}
        try:
            return {"ok": True, "questions": q.pending_questions() or []}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "pending_questions: %s" % e,
                    "questions": []}

    def agent_question_answer(self, request_id=None, answer=""):
        """0.6.1: (request_id, answer) -> {ok, answered}."""
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна"}
        try:
            ok = q.answer_human(int(request_id), str(answer or ""))
            return {"ok": True, "answered": bool(ok)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "answer_human: %s: %s"
                    % (type(e).__name__, e)}

    def agent_close_confirm(self, task_id=None, approve=True, comment=""):
        """0.6.1: (task_id, approve=True, comment="") -> {ok, status, confirmed}."""
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна"}
        try:
            tid = int(task_id)
        except (TypeError, ValueError):
            return {"ok": False, "message": "task_id должен быть числом"}
        try:
            ok = q.confirm_close(tid, decided_by="user", ok=bool(approve),
                                 note=str(comment or ""))
            return {"ok": True, "status": "closed" if ok else "not_closed",
                    "confirmed": bool(ok)}
        except TypeError:
            try:
                ok = q.confirm_close(tid, decided_by="user", ok=bool(approve))
                return {"ok": True, "status": "closed" if ok else "not_closed",
                        "confirmed": bool(ok)}
            except Exception as e2:  # noqa: BLE001
                return {"ok": False, "message": "confirm_close: %s" % e2}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "confirm_close: %s: %s"
                    % (type(e).__name__, e)}

    def agent_usage(self, task_id=None):
        """0.6.1: (task_id) -> {ok, steps_used, tokens_used, cost_rub, elapsed_sec}."""
        out = {"ok": False, "steps_used": 0, "tokens_used": 0,
               "cost_rub": "", "elapsed_sec": ""}
        try:
            tid = int(task_id)
        except (TypeError, ValueError):
            out["message"] = "task_id должен быть числом"
            return out
        q = self._q061()
        db_path = getattr(q, "db_path", "") if q is not None else ""
        if db_path:
            try:
                import sqlite3
                con = sqlite3.connect(db_path)
                try:
                    row = con.execute(
                        "SELECT steps_used, tokens_used, cost_rub, elapsed_sec "
                        "FROM v_task_usage_board WHERE id=?", (tid,)).fetchone()
                finally:
                    con.close()
                if row:
                    out.update({"ok": True, "steps_used": int(row[0] or 0),
                                "tokens_used": int(row[1] or 0),
                                "cost_rub": row[2] if row[2] is not None else "",
                                "elapsed_sec": int(row[3] or 0)})
                    return out
            except Exception:  # noqa: BLE001
                pass
        if q is not None:
            try:
                u = q.usage_of(tid) or {}
                out.update({"ok": True,
                            "steps_used": int(u.get("steps_used", 0) or 0),
                            "tokens_used": int(u.get("tokens_used", 0) or 0),
                            "cost_rub": u.get("cost_rub", ""),
                            "elapsed_sec": u.get("elapsed_sec", "")})
                return out
            except Exception:  # noqa: BLE001
                pass
        out["message"] = "usage недоступен (v3-схема или очередь не поднята)"
        return out

    def agent_sleep_state(self):
        """0.6.1: () -> {ok, sleeping, wake_at, need_work} (п.6)."""
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна",
                    "sleeping": False, "wake_at": "", "need_work": True}
        try:
            sleeping = bool(q.should_sleep())
            wake_at = ""
            try:
                con = getattr(q, "_connect", None)
                if callable(con):
                    with con(q.db_path) as c:
                        row = c.execute("SELECT wake_at FROM sleep_state "
                                        "WHERE id=1").fetchone()
                        if row:
                            wake_at = row[0] or ""
            except Exception:  # noqa: BLE001
                wake_at = ""
            return {"ok": True, "sleeping": sleeping, "wake_at": wake_at,
                    "need_work": not sleeping}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "should_sleep: %s" % e,
                    "sleeping": False, "wake_at": "", "need_work": True}

    def agent_wake(self):
        """0.6.1: () -> {ok, need_work} — кнопка «Разбудить»."""
        q = self._q061()
        if q is None:
            return {"ok": False, "message": "очередь недоступна"}
        try:
            r = q.wake(need_work=True) or {}
            return {"ok": True,
                    "need_work": bool(r.get("need_work", True))
                    if isinstance(r, dict) else True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "wake: %s: %s"
                    % (type(e).__name__, e)}

    def _prompts_dir061(self):
        """Каталог промптов: <рядом с config.json>/prompts, иначе v05_dev/prompts."""
        cands = []
        try:
            cp = str(getattr(self.svc, "cfg_path", "") or "")
            if cp:
                cands.append(os.path.join(os.path.dirname(cp), "prompts"))
        except Exception:  # noqa: BLE001
            pass
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            cands.append(os.path.join(here, "v05_dev", "prompts"))
            cands.append(os.path.join(here, "prompts"))
        except Exception:  # noqa: BLE001
            pass
        for c in cands:
            if c and os.path.isdir(c):
                return c
        return None

    # ---------------------------------------------------------------------- #
    # 0.9.3 (47aa6c4c, вариант B): НАВЫКИ (skills/*.yaml) — единый реестр
    # расширений; селект в настройках роли (без отдельной вкладки).
    # ---------------------------------------------------------------------- #
    def _skills_dir_hint(self):
        """Каталог навыков: рядом с config.json (пользовательские приоритетнее)."""
        try:
            cp = str(getattr(self.svc, "cfg_path", "") or "")
            if cp:
                return os.path.dirname(cp)
        except Exception:  # noqa: BLE001
            pass
        return None

    def agent_skills_list(self):
        """0.9.3: () -> {ok, skills:[{name,description,path,quarantine,tools_allow,levels}],
        active}. Карантин-навыки НЕ грузятся в агент, видны в UI с причиной."""
        try:
            from hive_agent import skills as _skills
            lst = _skills.list_skills(self._skills_dir_hint())
            cfg = getattr(self, "svc", None) and self.svc.cfg or {}
            active = (cfg.get("agent") or {}).get("skill") or ""
            return {"ok": True, "skills": lst, "active": active}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "%s: %s" % (type(e).__name__, e),
                    "skills": []}

    def agent_skill_set(self, name=""):
        """0.9.3: (name|'') -> {ok, active}. Снимает/ставит активный навык
        (config agent.skill). Карантин-навык ставить нельзя (ошибка в message)."""
        nm = str(name or "").strip()
        try:
            from hive_agent import skills as _skills
            if nm:
                meta, err = _skills.load_skill(nm, self._skills_dir_hint())
                if not meta:
                    return {"ok": False, "message": err or "навык не найден",
                            "active": nm}
            cfg = dict(self.svc.cfg or {})
            agent = dict(cfg.get("agent") or {})
            if nm:
                agent["skill"] = nm
            else:
                agent.pop("skill", None)
            cfg["agent"] = agent
            from api_core import save_config
            save_config(cfg, self.svc.cfg_path)
            self.svc.cfg = cfg
            return {"ok": True, "active": nm}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "%s: %s" % (type(e).__name__, e),
                    "active": nm}

    def agent_prompts_yaml_list(self):
        """0.6.1: () -> {ok, profiles:[{name,level,role,logic,path}]} (R6)."""
        d = self._prompts_dir061()
        if not d:
            return {"ok": True, "profiles": []}
        prof = []
        try:
            import re as _re
            for fn in sorted(os.listdir(d)):
                if not fn.endswith(".yaml"):
                    continue
                name = fn[:-5]
                lvl, role, logic = "", "", ""
                try:
                    with io.open(os.path.join(d, fn), "r", encoding="utf-8",
                                 errors="replace") as f:
                        txt = f.read()
                    mm = _re.search(r"^[\s-]*match\s*:", txt, _re.M)
                    if mm:
                        block = txt[mm.start():mm.start() + 500]
                        g = _re.search(r"level\s*:\s*([\w-]+)", block)
                        lvl = g.group(1) if g else ""
                        g = _re.search(r"role\s*:\s*([\w_]+)", block)
                        role = g.group(1) if g else ""
                        g = _re.search(r"logic\s*:\s*([\w_]+)", block)
                        logic = g.group(1) if g else ""
                except Exception:  # noqa: BLE001
                    pass
                prof.append({"name": name, "level": lvl, "role": role,
                             "logic": logic, "path": os.path.join(d, fn)})
            return {"ok": True, "profiles": prof}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "%s: %s" % (type(e).__name__, e),
                    "profiles": []}

    def agent_prompts_yaml_get(self, name=""):
        """0.6.1: (name) -> {ok, name, yaml} (R6)."""
        d = self._prompts_dir061()
        import re as _re
        safe = _re.sub(r"[^\w.-]", "_", str(name or ""))
        if not d or not safe:
            return {"ok": False, "message": "профиль не найден", "name": name}
        p = os.path.join(d, safe + ".yaml")
        if not os.path.isfile(p):
            return {"ok": False, "message": "файл не найден: %s.yaml" % safe,
                    "name": name}
        try:
            with io.open(p, "r", encoding="utf-8", errors="replace") as f:
                return {"ok": True, "name": safe, "yaml": f.read()}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "%s: %s" % (type(e).__name__, e),
                    "name": safe}
    def agent_new_session(self):
        """Новая сессия агента (очистить UI, создать новый session_id)."""
        # Для MVP: просто сбросить состояние
        self._agent_session_id = None
        self._agent_error = None
        return {"ok": True}

    # ---------------------------------------------------------------------- #
    # M2: подтверждение инструмента — ключ (task_id, tool_call_id)
    # ---------------------------------------------------------------------- #
    def tool_confirm(self, tool_call_id, allow, decision=None, task_id=None):
        """Ответ на подтверждение инструмента (v0.3.4: decision once|session|always).

        Идемпотентно: если подтверждения уже нет (истёк срок / нажали второй раз) —
        возвращаем ok+already вместо ошибки, чтобы UI не «ломал» кнопку.

        M2 (гонка confirm, спека §Б.1.2 п.3): ключ записи = (task_id,
        tool_call_id). При `task_id=None` ищем ЕДИНСТВЕННЫЙ pending с этим
        `tool_call_id` (старый UI 0.5.x/M1 работает без изменений); при
        заданном `task_id` — точное попадание, снимается ровно нужный.
        """
        decision = decision if decision in ("once", "session", "always") else "once"
        with self._agent_pending_lock:
            key = _m2_pick_pending_key(self._agent_pending, tool_call_id, task_id)
            rec = self._agent_pending.get(key) if key is not None else None
        if not rec:
            return {"ok": True, "already": True,
                    "message": "подтверждение уже обработано или срок ожидания истёк"}
        if rec.get("decision") is not None:
            return {"ok": True, "already": True}
        # 0.9.3 (47aa6c4c, A4): для mcp:* в P0 только «once» — «на сессию»/«всегда»
        # не действуют (RO-by-default; иначе ломается approve-гейт MCP).
        if str(rec.get("name") or "").startswith("mcp:"):
            decision = "once"
        rec["allow"] = bool(allow)
        rec["decision"] = decision
        with self._agent_pending_lock:
            self._agent_pending.pop(key, None)          # M2-FIX FIX-1: снять запись
        rec["event"].set()
        tid = key[0] if isinstance(key, tuple) and len(key) == 2 else None
        return {"ok": True, "decision": decision, "tool_call_id": tool_call_id,
                "task_id": tid}

    def rag_reindex(self, workdirs):
        """Запуск инжеста RAG в фоне."""
        if not HAVE_AGENT:
            return {"ok": False, "message": "пакет hive_agent не найден"}
        if not workdirs:
            return {"ok": False, "message": "добавьте каталоги"}

        try:
            from hive_agent import rag

            cfg_dict = self.svc.cfg
            agent_cfg = AgentConfig.from_dict(cfg_dict, workdirs=workdirs)

            db_path = self._app_db_path()   # NEW-T15b/T15 (key_alfa #1905)
            store = Store(db_path)

            # Собрать файлы
            files = list(rag.collect_files(workdirs))
            if not files:
                return {"ok": False, "message": "файлы не найдены (.md/.txt)"}

            # Инжест в фоне
            def ingest_worker():
                try:
                    inserted, skipped = rag.ingest(
                        files,
                        agent_cfg.api_base,
                        agent_cfg.api_token,
                        store
                    )
                    self._agent_events.put({
                        "type": "rag_done",
                        "inserted": inserted,
                        "skipped": skipped
                    })
                except Exception as e:
                    self._agent_events.put({
                        "type": "error",
                        "message": "RAG инжест: %s" % str(e)
                    })

            threading.Thread(target=ingest_worker, daemon=True).start()
            return {"ok": True, "job_id": "rag_%d" % int(time.time())}

        except Exception as e:
            return {"ok": False, "message": "ошибка RAG: %s" % str(e)}

    def rag_status(self):
        """Статус RAG."""
        if not HAVE_AGENT:
            return {"ok": False, "message": "пакет hive_agent не найден"}

        try:
            db_path = self._app_db_path()   # NEW-T15b/T15 (key_alfa #1905)
            store = Store(db_path)
            count = store.rag_count()
            return {"ok": True, "chunks": count}
        except Exception as e:
            return {"ok": False, "message": str(e)}


def _app_db_path(self):
    """0.9.6 NEW-T15 (key_alfa #1905): единый путь sqlite: db.path из config
    -> legacy agent.sqlite_path -> дефолт. В exe __file__ = _MEIPASS (временный),
    поэтому якорь = _m1_anchor_dir() (каталог exe/frozen или config.json).
    Зеркало _v05_db_path из agent_tab.py (там self=JsApi; тут self=.svc-объект).
    """
    svc = getattr(self, "svc", None)
    cfg = getattr(svc, "cfg", None)
    cfg = cfg if isinstance(cfg, dict) else {}
    db = cfg.get("db")
    p = ""
    if isinstance(db, dict) and str(db.get("path") or "").strip():
        p = db.get("path")
    else:
        legacy = (cfg.get("agent") or {}).get("sqlite_path", "")
        p = str(legacy or "").strip() or "hive.db"
    if not os.path.isabs(p):
        p = os.path.join(_m1_anchor_dir(), p)
    return p


def _m1_anchor_dir():
    """0.9.6 (NEW-T11): каталог для «hive.db по умолчанию» — НЕ __file__.

    В PyInstaller ONEFILE __file__ = sys._MEIPASS (временный каталог, удаляется
    при выходе) -> БД очереди исчезала и диспетчер её не видел. Берём каталог
    config.json (в frozen — каталог exe), как это уже делает _v05_cfg_dir().
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    try:
        from api_core import config_path
        return str(config_path().parent)
    except Exception:  # noqa: BLE001
        return os.path.dirname(os.path.abspath(__file__))

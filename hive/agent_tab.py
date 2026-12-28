# -*- coding: utf-8 -*-
"""agent_tab.py — S4 (f4469eda): интеграция пакета hive_agent в клиент.

Задача d488332d. Пакет hive_agent НЕ правится — модуль только адаптирует его.

Состав:
  RequestsLikeApi — адаптер api_core.ApiClient -> requests-подобный интерфейс
                    (AgentLoop ждёт api.post(path, json=..., timeout=...) с
                    .raise_for_status()/.json() и e.response.status_code).
  AgentService    — владелец AgentLoop: threading.Thread, queue.Queue событий,
                    threading.Event stop, confirm-гейт (блокирующий колбэк).
  _JS_METHODS     — методы JsApi (agent_start/poll/stop/status/tool_confirm/...).
  open_agent_window — вкладка «Агент» для tkinter-fallback (Toplevel).
  install()       — подключение к клиенту (service.agent + патч JsApi/run_tk).
  install_hook()  — обёртка api_core.load_config (точка подключения без правки
                    тела hive_client.py, см. комментарий внизу файла).

Секреты: токен берётся из config.json клиента (service.cfg['token']) и НЕ
логируется/не отдаётся в JS (наружу только маска).
"""
from __future__ import annotations

import json
import sys
import os
import queue
import threading
import time
import types
import urllib.error
import urllib.request

# --- пакет hive_agent (копируется в корень клиента, см. copy_agent_package.bat)
try:
    from hive_agent import AgentConfig, AgentLoop, Store
    HAVE_AGENT = True
    AGENT_IMPORT_ERROR = ""
except Exception as _e:  # noqa: BLE001
    HAVE_AGENT = False
    AGENT_IMPORT_ERROR = "%s: %s" % (type(_e).__name__, _e)
    AgentConfig = AgentLoop = Store = None


def _dialog_kind(name):
    """Константа диалога pywebview без DeprecationWarning (v0.3.1, f89fbdcb).

    pywebview>=5.1: webview.FileDialog.OPEN|FOLDER|SAVE; в старых версиях этих
    констант нет — тогда старые webview.OPEN_DIALOG/FOLDER_DIALOG/SAVE_DIALOG
    (обращение к ним и печатало «... is deprecated and will be removed» в консоль).
    """
    import webview
    fd = getattr(webview, "FileDialog", None)
    if fd is not None:
        val = getattr(fd, name, None)
        if val is not None:
            return val
    return getattr(webview, name + "_DIALOG")


def _ensure_agent():
    """Ленивая попытка импорта пакета (после fallback-пути к канону)."""
    global HAVE_AGENT, AGENT_IMPORT_ERROR, AgentConfig, AgentLoop, Store
    if HAVE_AGENT:
        return True
    try:
        from hive_agent import AgentConfig as _C, AgentLoop as _L, Store as _S
        AgentConfig, AgentLoop, Store = _C, _L, _S
        HAVE_AGENT = True
        AGENT_IMPORT_ERROR = ""
        return True
    except Exception as e:  # noqa: BLE001
        AGENT_IMPORT_ERROR = "%s: %s" % (type(e).__name__, e)
        return False


# --------------------------------------------------------------------------- #
# v0.5.0 (199251a8): UI-мост — экран «Настройки» (kg_settings) + конвейер
# инструментов (tools_pipeline). Код v05_dev лежит РЯДОМ с клиентом (рядом с
# exe / в каталоге исходников) — импорт через sys.path (НЕ пакет, см. гайд
# key_gemma 199251a8_integration_guide §A). Мост тонкий: вся валидация/атомарность
# — в SettingsService (test_settings_v2.py, 60 PASS), мост только JSON-обвязка.
# Секреты наружу не уходят (get_view отдаёт маски).
# --------------------------------------------------------------------------- #

def _v05_dev_dir():
    """Каталог v05_dev рядом с клиентом (рядом с exe или в исходниках)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (here, os.path.dirname(here)):
        cand = os.path.join(base, "v05_dev")
        if os.path.isdir(cand):
            return cand
    return None


def _v05_import(modname):
    """Ленивый импорт модуля v05_dev (sys.path), кэш в sys.modules."""
    if modname in sys.modules:
        return sys.modules[modname]
    d = _v05_dev_dir()
    if d is None:
        raise ImportError("каталог v05_dev не найден рядом с клиентом (см. гайд 199251a8)")
    if d not in sys.path:
        sys.path.insert(0, d)
    return __import__(modname)

# --------------------------------------------------------------------------- #
# requests-подобный адаптер над api_core.ApiClient
# --------------------------------------------------------------------------- #

class _HttpError(Exception):
    """Ошибка HTTP с .response.status_code (как requests.HTTPError)."""

    def __init__(self, status_code, body):
        super().__init__("HTTP %s" % status_code)
        self.response = types.SimpleNamespace(status_code=status_code)
        self.body = body or ""


class _Resp:
    """Минимальный ответ: .status_code / .raise_for_status() / .json() / .text."""

    def __init__(self, status_code, body):
        self.status_code = int(status_code)
        self.text = body or ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _HttpError(self.status_code, self.text)

    def json(self):
        return json.loads(self.text) if self.text else {}


class RequestsLikeApi:
    """api.post(path, json=payload, timeout=N) поверх api_core.ApiClient.

    Использует base_url/token/_headers/_scrub клиента — токен не дублируется
    и не печатается. Сетевые ошибки -> _HttpError(0) (AgentLoop ретраит).
    """

    def __init__(self, client):
        self.client = client

    def post(self, path, json=None, timeout=None):
        url = self.client.base_url + path
        data = json_module.dumps(json or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers=self.client._headers())
        try:
            with urllib.request.urlopen(req, timeout=timeout or 120) as r:
                return _Resp(r.status, r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            return _Resp(e.code, self.client._scrub(body))
        except Exception as e:  # noqa: BLE001  (сеть/timeout -> ретрай в AgentLoop)
            raise _HttpError(0, self.client._scrub("%s: %s" % (type(e).__name__, e)))


json_module = json


# --------------------------------------------------------------------------- #
# AgentService — один активный агент-поток на клиент
# --------------------------------------------------------------------------- #

# v0.3.4 (99446aca): четыре уровня отношения к потенциально опасным действиям
# (run_python_script и write-операции Jira/Zabbix/ITCRM/http). Уровень хранится в
# config.json (agent.confirm_policy); «разрешить на время сессии» живёт только в памяти.
POLICIES = ("deny_always", "ask", "allow_session", "allow_always")
POLICY_LABELS = {
    "deny_always": "Всегда запрещать опасные действия",
    "ask": "Всегда спрашивать",
    "allow_session": "Разрешить на время сессии",
    "allow_always": "Разрешить всегда",
}


class AgentService:
    """Обвязка AgentLoop: поток, очередь событий, stop, confirm-гейт."""

    def __init__(self, service):
        self.svc = service                 # hive_client.Service
        self.events = queue.Queue()
        self.stop_ev = threading.Event()
        self._thread = None
        self._loop = None
        self._store = None
        self._session_id = None
        self._lock = threading.Lock()
        # v0.3.4 (99446aca): tool_call_id -> {event, allow, decision, created_at,
        # expires_at, name, args}. Регистрация и ответ идемпотентны, есть TTL.
        # Раньше повторная регистрация того же tool_call_id затирала первую запись:
        # ответ освобождал только вторую, а первый поток ждал Event, который уже никто
        # не мог установить -> «нажал кнопку позже — агент больше не функционирует».
        self._pending = {}
        self._policy_session = None        # оверрайд политики на текущую сессию
        # v0.3.7 (4820cd03, Пакет A): ожидающие запросы значения у человека.
        # hid -> {event, value, state, kind, question, hint, created_at, expires_at};
        # TTL и идемпотентность — по образцу _pending (v0.3.4 / 99446aca).
        self._pending_human = {}
        self._status = "idle"
        self._usage = {}
        self._t0 = 0.0
        self._last_error = ""
        # v0.4.1 (9686f513, P2-7): «разрешить на сессию» чиним по-честному.
        # В 0.4.0 память грантов жила в AgentLoop, а AgentLoop пересоздаётся в
        # start() на КАЖДУЮ новую задачу -> «на сессию» фактически означало «до
        # следующего нажатия «Старт»». Держим здесь: живёт до перезаложения
        # приложения и НЕ пишется в config.json (в отличие от «разрешить всегда»).
        self._granted_session = set()
        # v0.5.0 (199251a8): ленивый кэш сервисов UI-моста (settings/tools)
        self._ui_v05 = {}
        self._queue = None          # M1 (0.6.0): Queue(db) задачи, взятой из очереди
        self._dispatcher = None     # M2 (0.6.0): диспетчер (пул потоков, max_parallel)
        self._store_pool = None     # M4 (0.8.0): ThreadStorePool (per-thread Store)

        # 0.9.8 (0b330c39 P0/key_gemma, план S1 owner key_alfa): АВТОСТАРТ движка
        # peer-2-peer. Раньше диспетчер поднимался только кнопкой agent_start
        # (удалена из UI) -> задачи навеки 'wait' (живой снимок человека 27.12:
        # hive.db 3 wait / 0 claim). Проверки: engine.queue is False -> не
        # поднимаем (ветка 0.5.x хранит одиночный запуск), HAVE_AGENT; отсутствие
        # БД не роняет конструктор (движок поднимется позже кнопкой/при
        # следующем старте; _get_dispatcher ленив).
        try:
            if self._dispatcher is None:
                _cfg = dict(getattr(getattr(self, "svc", None), "cfg", None) or {})
                _qon = False
                try:
                    _qon = bool(_m2_queue_enabled(_cfg, _cfg) and HAVE_AGENT)
                except Exception:
                    _qon = False
                if _qon:
                    self._get_dispatcher(_cfg)     # ленивый синглтон: Queue+Store+start
                    try:
                        self.svc.log("engine autostart: dispatcher up (level=%s)"
                                     % _m2_level_of(_cfg, _cfg))
                    except Exception:
                        pass
        except Exception as _e:
            try:
                _db_p_g27 = None
                try:
                    _dbs_g27 = (getattr(getattr(self, "svc", None), "cfg", None)
                                or {}).get("db")
                    _db_p_g27 = _dbs_g27.get("path") if isinstance(_dbs_g27, dict) else None
                except Exception:  # noqa: BLE001
                    _db_p_g27 = None
                if _db_p_g27 and ("unable to open database file" in str(_e)
                                 or "file is not a database" in str(_e)):
                    # ka_g27_autostart_hint (G27-c): понятная причина вместо сырого
                    # OperationalError — человек видит, ЧТО и ГДЕ unavailable.
                    self.svc.log("БД недоступна по пути %s: %s" % (_db_p_g27, _e))
                self.svc.log("engine autostart FAILED: %s: %s"
                             % (type(_e).__name__, _e))
            except Exception:
                pass

    # -- служебное ---------------------------------------------------------- #
    def _cfg_dir(self):
        try:
            from api_core import config_path
            return config_path().parent
        except Exception:  # noqa: BLE001
            return None

    def _build_agent_cfg(self, model, workdirs, extra):
        """config.json клиента -> AgentConfig (api_url/token -> api_base/api_token)."""
        raw = dict(self.svc.cfg or {})
        raw.setdefault("api_base", raw.get("api_url"))
        raw["api_token"] = raw.get("token", "")
        agent_sec = dict(raw.get("agent") or {})
        for k in ("max_steps", "max_tokens", "max_context_tokens",
                  "rag_enabled", "rag_top_k",
                  "rerank_enabled", "request_timeout", "log_dir", "db_path",
                  "tools_allowed", "confirm_policy", "confirm_timeout_sec",
                  "confirm_policy_tools"):
            if extra and k in extra and extra[k] is not None:
                agent_sec[k] = extra[k]
        raw["agent"] = agent_sec
        cfg = AgentConfig.from_dict(raw, model=model, workdirs=list(workdirs or []))
        # оверрайд политики «на эту сессию» (в config.json НЕ пишется)
        if self._policy_session:
            cfg.confirm_policy = self._policy_session
        # v0.3.7 (4820cd03, Пакет A): канал запроса значения у человека. Живой
        # провайдер даёт await_human реальный ответ; если UI не готов — поток
        # получит честный timeout/declined, а не выдуманное значение.
        cfg.human_prompt = self.human_prompt
        # v0.4.4 (646a286d): канал безопасной записи кредитов (credential_setup).
        # AgentConfig хранит произвольные атрибуты? — нет: dataclass без слотов,
        # поэтому атрибут появляется динамически, как и human_prompt выше.
        cfg.cred_write = self.cred_write
        if extra:
            if extra.get("rag_top_k") is not None:
                cfg.rag_top_k = int(extra["rag_top_k"])
            if extra.get("rerank") is not None:
                cfg.rerank_enabled = bool(extra["rerank"])
            if extra.get("max_steps") is not None:
                cfg.max_steps = int(extra["max_steps"])
            if extra.get("max_tokens") is not None:
                cfg.max_tokens = int(extra["max_tokens"])
            # v0.4.4 (646a286d): бюджет контекста задачи (0 = выключить трим)
            if extra.get("max_context_tokens") is not None:
                cfg.max_context_tokens = int(extra["max_context_tokens"])
        return cfg

    def _db_path(self, cfg):
        p = cfg.db_path or "hive.db"
        if not os.path.isabs(p):
            base = self._cfg_dir() or _m1_anchor_dir()
            p = os.path.join(str(base), p)
        return p

    # -- confirm-гейт ------------------------------------------------------- #
    def _confirm_cb(self, tool_call_id, name, args, meta=None):
        """Блокирующий колбэк для AgentLoop (вызывается из агент-потока).

        v0.3.4 (99446aca):
        - повторный вызов с тем же tool_call_id НЕ затирает запись, а работает с ней же
          (иначе карточка в UI теряет свой Event и поток блокируется навсегда);
        - ожидание ограничено agent.confirm_timeout_sec (0 = ждать бессрочно, как раньше);
        - по истечении срока поток отвечает отказом и публикует tool_confirm_expired,
          поэтому агент продолжает работу вместо вечного простоя.
        """
        timeout = self._confirm_timeout_sec()
        # 0.9.3 (47aa6c4c, A4/Q3): для mcp:* — ОТДЕЛЬНЫЙ TTL mcp_confirm_timeout_sec
        # секции mcp (дефолт 120 с); истечение = deny (как выше).
        if str(name or "").startswith("mcp:"):
            try:
                timeout = max(0, int(((self.svc.cfg or {}).get("mcp") or {})
                                      .get("mcp_confirm_timeout_sec", 120)))
            except (TypeError, ValueError, AttributeError):
                timeout = 120
        with self._lock:
            rec = self._pending.get(tool_call_id)
            fresh = rec is None
            if fresh:
                rec = {"event": threading.Event(), "allow": False, "decision": None,
                       "created_at": time.time(), "name": name, "args": args,
                       "meta": meta or {},
                       "expires_at": (time.time() + timeout) if timeout > 0 else None}
                self._pending[tool_call_id] = rec
        self._status = "waiting_confirm"
        if fresh:
            self.events.put({"type": "tool_confirm_timer", "tool_call_id": tool_call_id,
                             "timeout_sec": timeout})
        while True:
            if rec["event"].wait(0.25):      # ответ/stop разблокируют
                break
            if self.stop_ev.is_set():
                break
            if rec["expires_at"] is not None and time.time() > rec["expires_at"]:
                with self._lock:
                    self._pending.pop(tool_call_id, None)
                self._status = "running"
                self.events.put({"type": "tool_confirm_expired",
                                 "tool_call_id": tool_call_id, "name": name,
                                 "timeout_sec": timeout})
                self.svc.log("confirm timeout: %s (%d s)" % (name, timeout), "WARN")
                return False
        with self._lock:
            self._pending.pop(tool_call_id, None)
        self._status = "running"
        return bool(rec["allow"])

    def confirm(self, tool_call_id, allow, decision=None):
        """Ответ UI на запрос подтверждения (decision: once|session|always).

        v0.3.4 (99446aca): ответ идемпотентен — запоздалый/повторный клик больше не
        возвращает «нет ожидающего подтверждения» и не может согласовать уже закрытый
        вызов. «На сессию»/«всегда» передаются в AgentLoop.grant_tool, «всегда» ещё и
        сохраняется в config.json.
        """
        allow = bool(allow)
        # v0.4.1 (9686f513, P2-7): «batch» = «разрешить всё в ЭТОМ шаге»
        decision = decision if decision in ("once", "session", "always", "batch") else "once"
        with self._lock:
            rec = self._pending.get(tool_call_id)
        if not rec:
            return {"ok": True, "already": True,
                    "message": "подтверждение уже обработано или срок ожидания истёк"}
        if rec.get("decision") is not None:
            return {"ok": True, "already": True}
        # 0.9.3 (47aa6c4c, A4): для mcp:* только «once» — «на сессию»/«всегда»/пакет
        # НЕ действуют (RO-by-default; иначе политика ломает approve-гейт MCP).
        if str(rec.get("name") or "").startswith("mcp:"):
            decision = "once"
        name = rec.get("name") or ""
        loop = self._loop
        if allow and decision in ("session", "always"):
            # память сервиса — то, что переживёт пересоздание AgentLoop (P2-7)
            if name:
                self._granted_session.add(name)
            if loop is not None:
                try:
                    loop.grant_tool(name, decision)
                except Exception as e:  # noqa: BLE001
                    self.svc.log("grant_tool failed: %s" % e, "WARN")
            else:
                # ka_g34_grant (key_alfa rest#22): путь ДВИЖКА (вкладка «Задачи») — self._loop
                # здесь None, живой цикл живёт в диспетчере. Без этой ветки «на сессию»
                # не применялось ни к чему (находка G34).
                try:
                    _d = getattr(self, "_dispatcher", None)
                    if _d is not None and hasattr(_d, "grant_tool"):
                        _d.grant_tool(name, decision)
                    elif getattr(self.svc, "_agent_dispatcher", None) is not None:
                        self.svc._agent_dispatcher.grant_tool(name, decision)
                except Exception as e:  # noqa: BLE001
                    self.svc.log("grant_tool(dispatcher) failed: %s" % e, "WARN")
            if decision == "always":
                self._persist_granted(name)
        elif allow and decision == "batch":
            # P2-7: пакет текущего шага. Никуда не персистится и живёт до конца
            # шага (сбрасывает сам AgentLoop) — на следующем шаге спросим снова.
            if loop is None:
                # потока агента уже нет: честный отказ вместо молчаливого «ok»
                return {"ok": False, "message": "агент остановлен — пакет не применён"}
            cands = list((rec.get("meta") or {}).get("batch_candidates") or [])
            if name and name not in cands:
                cands.insert(0, name)
            try:
                loop.batch_grant_many(cands)
            except Exception as e:  # noqa: BLE001
                self.svc.log("batch_grant_many failed: %s" % e, "WARN")
            self.svc.log("confirm: пакет шага для %d инструментов: %s"
                         % (len(cands), ", ".join(cands)))
        rec["allow"] = allow
        rec["decision"] = decision
        rec["event"].set()
        return {"ok": True, "decision": decision, "tool_call_id": tool_call_id}

    # -- политика «опасных действий» (v0.3.4, 99446aca) ---------------------- #
    def _confirm_timeout_sec(self):
        try:
            v = int(((self.svc.cfg or {}).get("agent") or {}).get("confirm_timeout_sec", 120))
        except (TypeError, ValueError):
            v = 120
        return max(0, v)

    def policy(self):
        agent = ((self.svc.cfg or {}).get("agent") or {})
        persisted = str(agent.get("confirm_policy") or "ask")
        if persisted not in POLICIES:
            persisted = "ask"
        return {"policy": self._policy_session or persisted, "persisted": persisted,
                "session_override": self._policy_session or "",
                "timeout_sec": self._confirm_timeout_sec(),
                "policies": list(POLICIES), "policy_labels": dict(POLICY_LABELS),
                "granted_always": [str(x) for x in (agent.get("confirm_policy_tools") or [])],
                # P2-7: что уже разрешено на эту сессию (в файл НЕ пишется)
                "granted_session": sorted(self._granted_session)}

    def set_policy(self, policy=None, timeout_sec=None):
        """Сменить уровень (persist в config.json) и/или срок ожидания ответа."""
        from api_core import save_config
        pol = str(policy).strip().lower() if policy else None
        if pol is not None and pol not in POLICIES:
            return {"ok": False, "message": "неизвестный уровень: %s" % pol}
        cfg = dict(self.svc.cfg or {})
        agent = dict(cfg.get("agent") or {})
        changed = []
        if pol is not None:
            agent["confirm_policy"] = pol
            self._policy_session = pol if pol != "ask" else None
            changed.append("confirm_policy")
        if timeout_sec is not None:
            try:
                agent["confirm_timeout_sec"] = max(0, int(timeout_sec))
            except (TypeError, ValueError):
                return {"ok": False, "message": "timeout_sec должен быть целым числом"}
            changed.append("confirm_timeout_sec")
        if not changed:
            return {"ok": False, "message": "нечего сохранять"}
        cfg["agent"] = agent
        try:
            save_config(cfg, self.svc.cfg_path)
        except OSError as e:
            return {"ok": False, "message": "не удалось сохранить config: %s" % e}
        self.svc.cfg = cfg
        self.svc.log("agent policy: %s" % ",".join(changed))
        return {"ok": True, "changed": changed, "policy": self.policy()}

    def _persist_granted(self, tool_name):
        """«Разрешить всегда» по конкретному инструменту -> agent.confirm_policy_tools."""
        if not tool_name:
            return
        from api_core import save_config
        cfg = dict(self.svc.cfg or {})
        agent = dict(cfg.get("agent") or {})
        lst = [str(x) for x in (agent.get("confirm_policy_tools") or [])]
        if tool_name in lst:
            return
        lst.append(tool_name)
        agent["confirm_policy_tools"] = lst
        cfg["agent"] = agent
        try:
            save_config(cfg, self.svc.cfg_path)
            self.svc.cfg = cfg
            self.svc.log("policy: %s добавлен в «разрешить всегда»" % tool_name)
        except OSError as e:
            self.svc.log("policy persist failed: %s" % e, "WARN")

    # -- управление --------------------------------------------------------- #
    def start(self, model, workdirs, task, extra=None, task_id=None):
        _ensure_agent()
        if not HAVE_AGENT:
            return {"ok": False, "message": "пакет hive_agent не найден: %s"
                    % AGENT_IMPORT_ERROR}
        extra = dict(extra or {})
        # M2 (0.6.0): движок 0.6.0 (очередь + диспетчер) — единственный вход.
        # Guard «агент уже работает» СНЯТ: второй/третий запуск ставятся в
        # очередь и идут параллельно (до max_parallel = 1/2/3 из S7).
        # Guard остаётся ТОЛЬКО в ветке «без очереди» (extra["engine"]["queue"]
        # is False — одиночный запуск 0.5.x, регресс test_backcompat_053.py).
        if not _m2_queue_enabled(extra, getattr(self.svc, "cfg", None)):
            if self._thread and self._thread.is_alive():
                return {"ok": False, "message": "агент уже работает — нажмите Stop"}
        if not workdirs:
            return {"ok": False, "message": "добавьте хотя бы один каталог (workdirs)"}
        # M1 (0.6.0): task_id (аргумент или extra["task_id"]) -> очередь как
        # единственный вход (claim_task/claim_next + lease). Без task_id —
        # поведение 0.5.x побайтово: очередь не вызывается, budget=None, 1 поток.
        queue_obj = None
        queue_row = None
        if _m1_has_task_id(extra, task_id):
            try:
                # 0.9.6 NEW-T15: очередь при task_id = та же БД (db.path).
                if isinstance(extra, dict):
                    extra.setdefault("queue_db", _v05_db_path(self))
                queue_obj = _m1_make_queue(extra)
            except Exception as e:  # noqa: BLE001
                return {"ok": False,
                        "message": "очередь недоступна: %s: %s" % (type(e).__name__, e)}
            queue_row, q_msg = _m1_resolve_queue_entry(
                extra, task_id, queue_obj,
                worker_id=_m1_worker_id(), lease_sec=_m1_lease_sec(extra))
            if q_msg:
                return {"ok": False, "message": q_msg}
            if queue_row is not None:
                extra["task_id"] = str(queue_row.get("id"))
                if not (task or "").strip():
                    task = str(queue_row.get("prompt") or "")
        self._queue = queue_obj
        if not (task or "").strip():
            return {"ok": False, "message": "пустая задача"}
        # M2 (0.6.0): без task_id -> диспетчер (submit в очередь, пул потоков).
        if _m2_queue_enabled(extra, getattr(self.svc, "cfg", None)) \
                and not _m1_has_task_id(extra, task_id):
            disp, dmsg = self._get_dispatcher(extra)
            if disp is None:
                return {"ok": False, "message": dmsg or "движок 0.7.0 недоступен"}
            _lv = _m2_level_of(extra, getattr(self.svc, "cfg", None))
            _mp = _m2_max_parallel(_lv)
            try:
                _tid = disp.submit(title=(task or "")[:80], prompt=task, level=_lv)
            except Exception as e:  # noqa: BLE001
                return {"ok": False,
                        "message": "не удалось поставить задачу в очередь: %s: %s"
                                   % (type(e).__name__, e)}
            self.svc.log("agent queued: task_id=%s max_parallel=%s" % (_tid, _mp))
            return {"ok": True, "task_id": _tid, "session_id": None,
                    "max_parallel": _mp, "queued": True}
        try:
            cfg = self._build_agent_cfg(model, workdirs, extra or {})
            self._store = Store(self._db_path(cfg))
            self._session_id = self._store.create_session(
                cfg.model, task=task, workdirs=cfg.workdirs,
                max_steps=cfg.max_steps,
                config_json={"rag_enabled": cfg.rag_enabled,
                             "rag_top_k": cfg.rag_top_k})
            api = RequestsLikeApi(self.svc.client)
            self.events = queue.Queue()
            self.stop_ev = threading.Event()
            self._usage = {}
            self._last_error = ""
            self._t0 = time.time()
            # P2-7: память сессии передаётся в НОВЫЙ AgentLoop — грант переживает
            # пересоздание цикла; в config.json эти имена не пишутся.
            self._loop = AgentLoop(cfg, api, self._store, self.events,
                                   self.stop_ev, self._confirm_cb,
                                   granted=sorted(self._granted_session))
            self._status = "running"
            self._thread = threading.Thread(
                target=self._run, args=(task, self._session_id), daemon=True)
            self._thread.start()
            self.svc.log("agent started: model=%s session=%s workdirs=%d"
                         % (cfg.model, self._session_id, len(cfg.workdirs)))
            return {"ok": True, "session_id": self._session_id,
                    "task_id": (extra or {}).get("task_id"),
                    "max_parallel": _m2_max_parallel(
                        _m2_level_of(extra or {}, getattr(self.svc, "cfg", None))),
                    "queued": False}
        except Exception as e:  # noqa: BLE001
            self._status = "error"
            self._last_error = str(e)
            self.svc.log("agent start failed: %s" % e, "ERROR")
            if (extra or {}).get("task_id") and self._queue is not None:
                try:
                    self._queue.finish(int(extra["task_id"]), "failed",
                                       error="agent start: %s" % e)
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": False, "message": str(e)}

    def _run(self, task, session_id):
        try:
            self._loop.run(task, session_id)
        except Exception as e:  # noqa: BLE001
            self._last_error = str(e)
            self.events.put({"type": "error", "message": str(e)})
        finally:
            self._status = "idle"

    def _get_dispatcher(self, extra=None):
        """M2 (0.6.0): ленивый синглтон диспетчера. -> (dispatcher|None, message|None).

        Импорт kg_dispatcher — толерантный: ImportError -> (None, "движок 0.6.0
        недоступен: ..."), UI не падает. ОДИН общий Store на процесс
        (self._store) — новые Store не создаются (M4 per-thread Store ещё нет).
        """
        if self._dispatcher is not None:
            return self._dispatcher, None
        try:
            kg_dispatcher = _v05_import("kg_dispatcher")
        except Exception as e:  # noqa: BLE001
            return None, "движок 0.7.0 недоступен: %s: %s" % (type(e).__name__, e)
        try:
            _kg_extra = dict(extra or {})
            # 0.9.6 NEW-T15 (key_alfa #1905): очередь = та же БД, что и
            # «Создать задачу» (db.path), иначе задачи не видны диспетчеру.
            _kg_extra.setdefault("queue_db", _v05_db_path(self))
            queue_obj = _m1_make_queue(_kg_extra)
        except Exception as e:  # noqa: BLE001
            return None, "очередь недоступна: %s: %s" % (type(e).__name__, e)
        store = self._store
        if store is None:
            try:
                # 0.9.6 NEW-T15b (key_alfa #1905): единый путь БД из config
                # (db.path -> legacy -> дефолт); в exe __file__ = _MEIPASS.
                db_path = _v05_db_path(self)
                store = Store(db_path)
                self._store = store
            except Exception as e:  # noqa: BLE001
                return None, "Store недоступен: %s: %s" % (type(e).__name__, e)
        lv = _m2_level_of(extra or {}, getattr(self.svc, "cfg", None))
        mp = _m2_max_parallel(lv)
        try:      # ka_g30_cfg (key_alfa rest#17): БЕЗ cfg движок падал на
            # AgentLoop(cfg=None) -> AttributeError 'NoneType' has no 'rag_enabled':
            # задача бралась, сессия = error, а task_queue получала 'done'.
            from hive_agent.config import AgentConfig as _AC30
            _cfg30 = _AC30.from_dict(dict(self.svc.cfg or {}))
            disp = kg_dispatcher.Dispatcher(
                queue=queue_obj, store=store,
                cfg=_cfg30,
                api_factory=lambda cfg: RequestsLikeApi(self.svc.client),
                max_parallel=mp, worker_id=_m1_worker_id(),
                lease_sec=_m1_lease_sec(extra or {}), level=lv,
                store_factory=self._make_store_factory(extra or {}),
                engine_sleep=self._engine_sleep_cfg(extra or {}),
                granted_session=self._granted_session,  # ka_g34_grant (key_alfa rest#22)
                confirm_cb=self._confirm_cb)  # ka_g29_fix (key_alfa rest#19)
            disp.start()
        except Exception as e:  # noqa: BLE001
            return None, "диспетчер не создан: %s: %s" % (type(e).__name__, e)
        self._dispatcher = disp
        # ka_g29_alias (key_alfa rest#21): agent_api.agent_poll читает
        # self._agent_dispatcher — без алиаса события движка автозапуска
        # (в т.ч. tool_confirm_required) в UI НЕ доезжают.
        self._agent_dispatcher = disp
        return disp, None

    def _make_store_factory(self, config=None):
        """M4 (0.8.0, f32c37c9): фабрика per-thread Store (или None = путь 0.7.1).

        engine.parallel == False -> None; иначе ThreadStorePool рядом с БД.
        """
        try:
            eng = (config or {}).get("engine")
            if isinstance(eng, dict) and eng.get("parallel") is False:
                return None
            if self._store_pool is None:
                db_path = self._v05_db_path(self)
                from m4_store_pool import ThreadStorePool
                self._store_pool = ThreadStorePool(db_path)
            return self._store_pool.acquire
        except Exception:  # noqa: BLE001
            return None

    def _engine_sleep_cfg(self, config=None):
        """M4: sleep-харнес из engine.idle_sleep_minutes (>0 = включён)."""
        try:
            eng = (config or {}).get("engine") or {}
            idle = int(eng.get("idle_sleep_minutes", 0) or 0)
            if idle <= 0:
                return None
            slp = int(eng.get("sleep_minutes", 60) or 60)
            return {"idle_minutes": idle, "sleep_minutes": slp}
        except Exception:  # noqa: BLE001
            return None

    # -- запрос значения у человека (v0.3.7, 4820cd03 Пакет A) ---------------- #
    def human_prompt(self, question, kind="input", timeout_sec=180, hint=""):
        """Блокирующий провайдер для агент-потока (ждёт его await_human через ctx).

        Возврат: строка — ответ; "" — отклонено; None — истёк срок/закрыто/стоп.
        Значение НЕ логируется и НЕ уходит в события (для otp/secret — тем более).
        """
        import uuid as _uuid
        hid = _uuid.uuid4().hex[:12]
        try:
            timeout = max(0, int(timeout_sec))
        except (TypeError, ValueError):
            timeout = 180
        rec = {"event": threading.Event(), "value": None, "state": "waiting",
               "kind": str(kind or "input"), "question": str(question or ""),
               "hint": str(hint or ""), "created_at": time.time(),
               "expires_at": (time.time() + timeout) if timeout > 0 else None}
        with self._lock:
            self._pending_human[hid] = rec
        self._status = "waiting_human"
        # в событие — только метадата (вопрос/вид/срок); значений секретов здесь нет
        self.events.put({"type": "human_prompt_required", "hid": hid,
                         "kind": rec["kind"], "question": rec["question"],
                         "hint": rec["hint"], "timeout_sec": timeout})
        self.svc.log("human_prompt: %s (kind=%s, %d s)"
                     % (rec["question"][:60], rec["kind"], timeout), "INFO")
        while True:
            if rec["event"].wait(0.25):
                break
            if self.stop_ev.is_set():
                break
            if rec["expires_at"] is not None and time.time() > rec["expires_at"]:
                break
        with self._lock:
            self._pending_human.pop(hid, None)
        self._status = "running"
        if rec["state"] == "waiting":          # сюда приходим по таймауту или по stop
            rec["state"] = "timeout"
        self.events.put({"type": "human_prompt_done", "hid": hid,
                         "state": rec["state"], "kind": rec["kind"],
                         "answer_len": len(rec["value"]) if isinstance(rec["value"], str) else 0})
        if rec["state"] == "answered":
            return rec["value"] if isinstance(rec["value"], str) else str(rec["value"] or "")
        if rec["state"] == "declined":
            return ""
        return None

    # ---- v0.4.4 (646a286d): безопасная запись кредитов по запросу агента ---------- #
    # Контракт для creds_tools.credential_setup:
    #   cred_write(section=, field=, question=, kind=, value=None) ->
    #       {ok, masked, len, sha8} | {ok:False, reason:declined|timeout|empty, error}
    # Значение НИКОГДА не возвращается агенту и не пишется в лог/события/store:
    # человек вводит его в маскированное поле UI, харнес кладёт в config.json сам.
    # Пишем raw read-modify-write рядом с exe (тот же файл, что читает load_config),
    # а не через svc.cfg: иначе любое последующее GUI-сохранение перезаписало бы
    # секцию своим снимком в памяти и кред «исчез» (тот же класс бага, что чинили
    # в v0.3.2 для postgres/ssh/http).
    _CRED_ALLOWED = {
        "jira": ("base_url", "url", "token", "pat", "username", "password"),
        "zabbix": ("url", "api_url", "api_token", "user", "password", "session_token",
                   "auth_mode"),
        "confluence": ("base_url", "url", "username", "password", "token", "pat",
                       "context_path", "api_prefix"),
        "itcrm": ("base_url", "url", "token", "api_key", "password"),
    }

    def cred_write(self, section="", field="", question="", kind="secret", value=None):
        """Спросить одно значение доступа и записать его в config.json (без контекста LLM)."""
        import hashlib
        allowed = self._CRED_ALLOWED.get(str(section or "").lower())
        if not allowed:
            return {"ok": False, "error": "неизвестная секция: %s" % section}
        if field not in allowed:
            return {"ok": False, "error": "поле %s не разрешено для %s" % (field, section)}
        section = str(section).lower()
        raw = value if isinstance(value, str) and value.strip() else None
        if raw is None:
            # спрашиваем человека через тот же канал, что и await_human (kind=secret
            # => поле маскированное, значение не логируется)
            ans = self.human_prompt(question=question or ("Введите %s.%s" % (section, field)),
                                    kind=("secret" if kind == "secret" else "input"),
                                    timeout_sec=180,
                                    hint="значение попадёт только в config.json")
            if ans is None:
                return {"ok": False, "reason": "timeout",
                        "error": "человек не ответил за 180 с"}
            if not str(ans).strip():
                return {"ok": False, "reason": "declined", "error": "отклонено человеком"}
            raw = str(ans)
        raw = raw.strip()
        if not raw:
            return {"ok": False, "reason": "empty", "error": "пустое значение"}

        path = getattr(self.svc, "cfg_path", None)
        try:
            from api_core import config_path
            if not path:
                path = config_path()
        except Exception:  # noqa: BLE001
            pass
        try:
            import json as _json
            from pathlib import Path as _P
            pth = _P(str(path))
            data = {}
            if pth.is_file():
                try:
                    data = _json.loads(pth.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    data = {}
            if not isinstance(data, dict):
                data = {}
            sec = data.get(section) if isinstance(data.get(section), dict) else {}
            sec[str(field)] = raw
            data[section] = sec
            pth.parent.mkdir(parents=True, exist_ok=True)
            pth.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            return {"ok": False, "error": "не удалось записать config.json: %s" % e}

        # синхронизируем снимок в памяти, чтобы GUI-сохранение не затёрло кред
        try:
            cfg = dict(self.svc.cfg or {})
            mem = dict(cfg.get(section) or {})
            mem[str(field)] = raw
            cfg[section] = mem
            self.svc.cfg = cfg
        except Exception:  # noqa: BLE001
            pass
        running = False
        try:
            running = bool(self.svc.agent and self.svc.agent.status().get("running"))
        except Exception:  # noqa: BLE001
            running = False
        # в лог — только секция/поле/длина (значения там быть не должно)
        self.svc.log("cred_write: %s.%s (len=%d)%s" % (
            section, field, len(raw), " (агент запущен -> применится со следующего запуска)"
            if running else ""))
        sha8 = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        masked = ("sk-****(len=%d)" % len(raw)) if raw.lower().startswith("sk-") \
            else "****(len=%d,sha8=%s)" % (len(raw), sha8)
        return {"ok": True, "masked": masked, "len": len(raw), "sha8": sha8,
                "applies": ("next_run" if running else "now")}

    def human_answer(self, hid, value=None, action="submit"):
        """Ответ UI на запрос значения. action: submit | decline.

        Идемпотентно: повторный/запоздалый ответ даёт already=true и никого
        повторно не разблокирует (иначе второй клик согласует уже закрытый вызов).
        """
        action = action if action in ("submit", "decline") else "submit"
        with self._lock:
            rec = self._pending_human.get(hid)
        if not rec:
            return {"ok": True, "already": True,
                    "message": "запрос уже закрыт (отвечено ранее или истёк срок)"}
        if rec.get("state") != "waiting":
            return {"ok": True, "already": True}
        if action == "decline":
            rec["state"] = "declined"
            rec["value"] = ""
        else:
            text = "" if value is None else str(value)
            if len(text) > 8192:               # защита контекста (await_human режет на 4096)
                text = text[:8192]
            if rec["kind"] in ("otp", "secret") and not text.strip():
                return {"ok": False,
                        "message": "пустое значение: введите код или отклоните запрос"}
            rec["state"] = "answered"
            rec["value"] = text
        rec["event"].set()
        # в лог — только длина: значение может быть OTP или токеном
        self.svc.log("human_answer: %s -> %s (len=%d)"
                     % (hid, rec["state"], len(rec["value"] or "")), "INFO")
        return {"ok": True, "state": rec["state"], "hid": hid}

    def stop(self, task_id=None):
        """M2 (0.6.0): task_id=None -> остановить ВСЕ (backward-compat 0.5.x);
        task_id задан -> отменить ТОЛЬКО эту задачу (dispatcher.cancel)."""
        if task_id is not None:
            disp = self._dispatcher
            if disp is None:
                return {"ok": False, "canceled": [],
                        "message": "движок 0.7.0 недоступен: диспетчер не поднят"}
            try:
                ok = bool(disp.cancel(task_id))
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "canceled": [],
                        "message": "ошибка отмены задачи %s: %s: %s"
                                   % (task_id, type(e).__name__, e)}
            return {"ok": ok, "canceled": ([task_id] if ok else []),
                    "task_id": task_id}
        self.stop_ev.set()
        with self._lock:
            for rec in self._pending.values():
                rec["allow"] = False
                rec["event"].set()
        # v0.3.7: «стоп» обязан разблокировать и ожидание ответа человека,
        # иначе поток агента висит до истечения timeout_sec.
        with self._lock:
            for rec in list(self._pending_human.values()):
                if rec.get("state") == "waiting":
                    rec["state"] = "timeout"
                    rec["value"] = None
                    rec["event"].set()
        # M2 (0.6.0): остановить ВСЕ активные задачи диспетчера (backward-compat)
        canceled = []
        disp = self._dispatcher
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

    def poll(self, task_id=None, since_id=0):
        """M2 (0.6.0): события диспетчера (каждое с task_id, курсор since_id)
        + локальная очередь 0.5.x. Старые ключи сохранены."""
        evs = []
        while True:
            try:
                evs.append(self.events.get_nowait())
            except queue.Empty:
                break
        for ev in evs:
            if ev.get("type") == "usage":
                self._usage = {k: v for k, v in ev.items() if k != "type"}
            elif ev.get("type") == "error":
                self._last_error = ev.get("message", "")
        running = bool(self._thread and self._thread.is_alive())
        d_poll = {}
        disp = self._dispatcher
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
                    evs.append(ev)
        n_active = 0
        if disp is not None:
            try:
                n_active = int(disp.running_count())
            except Exception:  # noqa: BLE001
                n_active = 0
        tasks = d_poll.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        max_parallel = d_poll.get("max_parallel")
        if max_parallel is None:
            max_parallel = _m2_max_parallel(
                _m2_level_of({}, getattr(self.svc, "cfg", None)))
        return {"events": evs, "running": bool(running or n_active > 0),
                "usage": self._usage,
                "status": self._status, "session_id": self._session_id,
                "elapsed": round(time.time() - self._t0, 1) if self._t0 else 0,
                "error": self._last_error or d_poll.get("error"),
                "tasks": tasks, "max_parallel": max_parallel,
                "n_active": n_active, "since_id": d_poll.get("since_id", since_id)}

    def status(self):
        return {"running": bool(self._thread and self._thread.is_alive()),
                "session_id": self._session_id, "status": self._status,
                "usage": self._usage, "have_agent": HAVE_AGENT,
                "import_error": AGENT_IMPORT_ERROR}

    def new_session(self):
        if self._thread and self._thread.is_alive():
            return {"ok": False, "message": "сначала остановите агента"}
        self._session_id = None
        self._usage = {}
        self._status = "idle"
        return {"ok": True}


# --------------------------------------------------------------------------- #
# JsApi-мост: agent_* методы (monkey-patch, без правки hive_client.py)
# --------------------------------------------------------------------------- #

# --- M1 (0.6.0): очередь как единственный вход (см. agent_api_m1.py) ------- #
def _m1_has_task_id(config, task_id):
    """Есть ли task_id (аргумент или config["task_id"]). Пустая строка = нет."""
    tid = task_id
    if tid is None and isinstance(config, dict):
        tid = config.get("task_id")
    if tid is None:
        return False
    return bool(str(tid).strip())


def _m1_worker_id():
    """worker_id процесса для lease: hive-<host>-<pid>."""
    try:
        import socket
        return "hive-%s-%d" % (socket.gethostname(), os.getpid())
    except Exception:  # noqa: BLE001
        return "hive-%d" % os.getpid()


def _m1_lease_sec(config):
    """Срок lease в секундах (config["lease_sec"], по умолчанию 300)."""
    try:
        v = int((config or {}).get("lease_sec", 300))
    except (TypeError, ValueError):
        v = 300
    return v if v > 0 else 300


def _m1_make_queue(config=None):
    """Queue(db) из v05_dev/kg_queue.py (M1). Бросает ImportError, если слоя нет.

    0.9.6 NEW-T15 (key_alfa #1905): дефолт БД = db.path из config (как
    «Создать задачу» через _v05_db_path), НЕ хардкод anchor/hive.db — иначе
    при нестандартном db.path диспетчер не видит задачи. Приоритет:
    queue_db -> db.path -> legacy agent.sqlite_path -> anchor/hive.db.
    """
    kg_queue = _v05_import("kg_queue")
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
        db_path = os.path.join(_m1_anchor_dir(), "hive.db")
    elif not os.path.isabs(db_path):
        db_path = os.path.join(_m1_anchor_dir(), db_path)
    return kg_queue.Queue(db_path)


def _m1_resolve_queue_entry(config, task_id, queue_obj, worker_id=None, lease_sec=300):
    """Чистый хелпер выбора входа M1. Возврат: (task_row|None, message|None).

    (None, None) -> task_id не передан: путь 0.5.x, очередь НЕ вызывается;
    (dict, None) -> задача взята из очереди (claim_task / claim_next);
    (None, str)  -> ошибка очереди (нет задачи / занята / lease) — UI не падает.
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


# --- M2 (0.6.0): диспетчер + пул потоков (см. agent_api_m2.py) ------------- #
_M2_FALLBACK_MAX = {"basic": 1, "mid": 2, "high": 3}
_M2_MODE_ALIASES = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}


def _m2_level_of(config, cfg=None):
    """Уровень S7 (basic|mid|high): config["level"] -> cfg["engine"]["level"] -> "basic"."""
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


def _m2_max_parallel(level):
    """max_parallel задач для уровня: 1-я компонента MODE_MAX (1/2/3)."""
    lv = _M2_MODE_ALIASES.get(str(level or "basic").strip().lower(), "basic")
    try:
        kg_settings = _v05_import("kg_settings")
        mm = getattr(kg_settings, "MODE_MAX", None) or {}
        row = mm.get(lv)
        if row:
            return max(1, int(row[0]))
    except Exception:  # noqa: BLE001
        pass
    return _M2_FALLBACK_MAX.get(lv, 1)


def _m2_queue_enabled(config, cfg=None):
    """False -> ветка «без очереди» (одиночный 0.5.x, guard на месте)."""
    eng = None
    if isinstance(config, dict) and isinstance(config.get("engine"), dict):
        eng = config["engine"]
    elif isinstance(cfg, dict) and isinstance(cfg.get("engine"), dict):
        eng = cfg["engine"]
    if isinstance(eng, dict) and eng.get("queue") is False:
        return False
    return True


def _js_agent_start(self, model, workdirs, task, config=None, task_id=None):
    """M1/M2: task_id (аргумент или config["task_id"]) -> вход через очередь."""
    return self.svc.agent.start(model, workdirs, task, config or {}, task_id=task_id)


def _js_agent_poll(self, task_id=None, since_id=0):
    """M2: агрегат диспетчера (task_id/since_id) + старые ключи 0.5.x."""
    return self.svc.agent.poll(task_id=task_id, since_id=since_id)


def _js_agent_stop(self, task_id=None):
    """M2: task_id=None -> остановить ВСЕ (backward-compat); иначе одну."""
    return self.svc.agent.stop(task_id=task_id)


def _js_agent_tasks(self):
    """M2: снимок диспетчера для карточек UI (M5)."""
    # 0.9.6 (d7152571, G7): метод называется agent_tasks (agent_api.py:1015);
    # runtime-alias tasks->agent_tasks из блока key_alfa остаётся для обратной совместимости.
    return self.svc.agent.agent_tasks()


def _js_agent_status(self):
    return self.svc.agent.status()


def _js_tool_confirm(self, tool_call_id, allow, decision=None):
    """Ответ на запрос подтверждения. decision: once|session|always (v0.3.4, 99446aca)."""
    return self.svc.agent.confirm(tool_call_id, allow, decision)


def _js_human_answer(self, hid, value=None, action="submit"):
    """v0.3.7 (4820cd03): ответ человека на await_human (значение в лог не пишем)."""
    return self.svc.agent.human_answer(hid, value, action)


def _js_agent_policy_get(self):
    """Текущий уровень отношения к опасным действиям + срок ожидания ответа."""
    return self.svc.agent.policy()


def _js_agent_policy_set(self, policy=None, timeout_sec=None):
    """Сменить уровень/срок (persist config.json). policy: deny_always|ask|allow_session|allow_always."""
    return self.svc.agent.set_policy(policy, timeout_sec)


def _js_agent_new_session(self):
    return self.svc.agent.new_session()


def _js_agent_settings_save(self, payload=None):
    """v0.3.5 (HR 9ef74cfc): ЯВНОЕ сохранение настроек вкладки «Агент» в config.json.

    Замечание человека 14.12: «не хватает кнопки "сохранить" после внесения
    изменений в используемые инструменты или переменные среды, в связи с чем
    возникает подозрение, что параметры не сохранились».

    Что чинит: до v0.3.5 выбор инструментов, каталоги, max_steps/max_tokens,
    RAG/rerank и модель жили только в памяти окна и терялись при закрытии
    (в config.json писались лишь политика подтверждения и панель интеграций).

    Правила (та же семантика, что у панели интеграций v0.3.3):
      * пишет только те ключи, которые реально пришли в payload (нет ключа = не трогаем);
      * неизвестные имена инструментов не теряются молча — возвращаются в `dropped`;
      * пустой tools_allowed = «все инструменты» (семантика v0.3.0 сохранена);
      * числа проверяются по диапазону, ошибка — текстом, а не молчанием;
      * если агент запущен, текущий прогон продолжается со СВОИМИ параметрами —
        честно возвращается в applies="next_run".
    """
    from api_core import save_config
    payload = payload if isinstance(payload, dict) else {}
    cfg = self.svc.cfg if isinstance(self.svc.cfg, dict) else {}
    agent = dict(cfg.get("agent") or {})
    changed, dropped = [], []

    def put(key, value):
        if agent.get(key) != value:
            agent[key] = value
            changed.append(key)

    if payload.get("model"):
        m = str(payload["model"]).strip()
        if m:
            put("model", m)
            if cfg.get("chat_model") != m:
                cfg["chat_model"] = m
                changed.append("chat_model")

    if isinstance(payload.get("workdirs"), list):
        wd = []
        for x in payload["workdirs"]:
            s = str(x).strip()
            if s and s not in wd:
                wd.append(s)
        put("workdirs", wd)

    # v0.4.4 (646a286d): max_steps 60 -> 300 (просьба человека); добавлен
    # max_context_tokens — бюджет контекста задачи (был nonexistent: история росла
    # неограниченно). Диапазон 16k..2M токенов, по умолчанию 450 000.
    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 262144),
                        ("max_context_tokens", 16384, 2000000),
                        ("rag_top_k", 1, 20)):
        if payload.get(key) is not None and str(payload.get(key)).strip() != "":
            try:
                v = int(payload[key])
            except (TypeError, ValueError):
                return {"ok": False, "message": "%s: нужно целое число" % key}
            if not (lo <= v <= hi):
                return {"ok": False, "message": "%s: диапазон %d..%d (получено %d)"
                        % (key, lo, hi, v)}
            put(key, v)

    for key in ("rag_enabled", "rerank_enabled"):
        if key in payload:
            put(key, bool(payload[key]))
    #0.7.1(HR85a31beb N6): переопределение моделей RAG/rerank и сервера.
    # Пустая строка = сброс переопределения (агент берёт из store.rag_settings()).
    for key in ("rag_model", "rerank_model", "rag_api_base"):
        if key in payload:
            v = str(payload.get(key) or "").strip()
            if v and v != agent.get(key):
                agent[key] = v
                changed.append(key)
            elif not v and agent.get(key):
                agent.pop(key, None)
                changed.append(key)

    if isinstance(payload.get("tools_allowed"), list):
        known = set()
        try:
            if _ensure_agent():
                from hive_agent import tools as _t
                known = {((s or {}).get("function") or {}).get("name", "")
                         for s in _t.registry()[0]}
        except Exception:  # noqa: BLE001
            known = set()
        lst = []
        for x in payload["tools_allowed"]:
            s = str(x).strip()
            if not s or s in lst:
                continue
            if known and s not in known:
                dropped.append(s)
                continue
            lst.append(s)
        put("tools_allowed", lst)

    if not changed:
        return {"ok": True, "changed": [], "dropped": dropped,
                "message": "изменений нет — всё уже сохранено",
                "config_path": str(getattr(self.svc, "cfg_path", "") or ""),
                "tools_allowed": agent.get("tools_allowed") or []}
    cfg = dict(cfg)
    cfg["agent"] = agent
    try:
        path = save_config(cfg, self.svc.cfg_path)
    except OSError as e:
        return {"ok": False, "message": "не удалось записать config.json: %s" % e}
    self.svc.cfg = cfg
    running = False
    try:
        running = bool(self.svc.agent and self.svc.agent.status().get("running"))
    except Exception:  # noqa: BLE001
        running = False
    self.svc.log("agent settings saved: %s%s" % (
        ",".join(changed),
        " (агент запущен — применится со следующего запуска)" if running else ""))
    return {"ok": True, "changed": changed, "dropped": dropped,
            "config_path": str(path), "applies": "next_run" if running else "now",
            "tools_allowed": agent.get("tools_allowed") or [],
            "message": "сохранено: " + ", ".join(changed)}


def _js_agent_settings(self):
    """Настройки вкладки «Агент» (без секретов: токен только маской)."""
    cfg = self.svc.cfg or {}
    agent = cfg.get("agent") or {}
    try:
        from api_core import mask_token
        tok = mask_token(cfg.get("token", ""))
    except Exception:  # noqa: BLE001
        tok = "****"
    return {
        "model": agent.get("model") or cfg.get("chat_model", ""),
        "workdirs": agent.get("workdirs") or [],
        "max_steps": int(agent.get("max_steps", 20)),
        "max_tokens": int(agent.get("max_tokens", 4096)),
        "rag_enabled": bool(agent.get("rag_enabled", True)),
        "rag_top_k": int(agent.get("rag_top_k", 5)),
        "rerank": bool(agent.get("rerank_enabled", False)),
        "confirm_tools": ["run_python_script"],
        # v0.3.4 (99446aca): уровень «опасных действий» и срок ожидания ответа
        "confirm_policy": agent.get("confirm_policy") or "ask",
        "confirm_timeout_sec": int(agent.get("confirm_timeout_sec", 120)),
        "confirm_policy_labels": dict(POLICY_LABELS),
        "token_masked": tok,
        "tools_allowed": agent.get("tools_allowed") or [],
        # v0.3.5 (HR 9ef74cfc): UI показывает, КУДА именно сохраняется
        "config_path": str(getattr(self.svc, "cfg_path", "") or ""),
        "have_agent": HAVE_AGENT,
        "import_error": AGENT_IMPORT_ERROR,
        # 0.9.3 (47aa6c4c): MCP-серверы для экрана расширений + активный навык
        "mcp_servers": _kg094_mcp_servers_view(self),
        "skill": agent.get("skill", "") or "",
    }




# --------------------------------------------------------------------------- #
# v0.3.3 (81679b76): панель «Интеграции и переменные среды» (UI-мост)
# --------------------------------------------------------------------------- #
# Замечание человека 14.12: «нужно в интерфейсе иметь возможность указания
# переменных сред для жиры / заббикса (заббикс там работает через 2FA, поэтому
# авторизация на портале выполняется с моим подтверждением)».
#
# Правила:
#  * секреты наружу НЕ отдаются: поле приходит как {set: true, mask: "sk-**(12)"};
#  * пустое значение при сохранении = «не менять» (как экран настроек v0.3.1);
#  * всё пишется в config.json (он вне git), изменения подхватываются БЕЗ
#    перезапуска: AgentConfig строится из service.cfg при каждом запуске агента;
#  * проверка соединения ходит теми же путём, что и инструменты (requests через
#    http_tools), поэтому учитывает allowed_hosts/SSL.

INTEG_SECTIONS = ("jira", "zabbix", "itcrm", "confluence", "http")

# поля, которые считаем секретными (наружу — только маска)
SECRET_FIELDS = {
    "jira": ("token", "pat", "password"),
    "zabbix": ("password", "api_token", "token", "session_token"),
    "itcrm": ("token", "api_key", "password"),
    "confluence": ("token", "pat", "password"),
    "http": (),   # secrets — dict, обрабатывается отдельно
}

# что UI вообще имеет право писать в секцию (иначе опечатка оседает в конфиге)
ALLOWED_FIELDS = {
    "jira": ("base_url", "url", "token", "pat", "username", "password", "verify_ssl",
             "timeout", "api_version"),
    "zabbix": ("url", "api_url", "api_token", "user", "password", "session_token",
               "auth_mode", "session_ttl_sec", "allowed_methods", "verify_ssl", "timeout"),
    "itcrm": ("base_url", "url", "token", "api_key", "password", "headers",
              "verify_ssl", "timeout"),
    "confluence": ("base_url", "url", "username", "token", "pat", "password",
                   "context_path", "api_prefix", "verify_ssl", "ca_bundle", "timeout"),
    "http": ("allowed_hosts", "allow_loopback", "timeout", "max_response_bytes",
             "max_context_chars"),
}

ENV_NAME_RE = __import__("re").compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _mask_val(v):
    """Маска значения: длину показываем, содержимое — нет."""
    if v in (None, ""):
        return {"set": False, "mask": ""}
    s = str(v)
    if s.lower().startswith("sk-") and len(s) > 6:
        return {"set": True, "mask": "sk-****" + "(len=%d)" % len(s)}
    return {"set": True, "mask": "****(len=%d)" % len(s)}


def _js_integ_get(self):
    """Секции интеграций + env для UI. Секретные поля — только маски."""
    cfg = self.svc.cfg or {}
    out = {"ok": True, "sections": {}, "secrets": {}, "env": [],
           "config_path": str(getattr(self.svc, "cfg_path", "") or "")}
    for name in INTEG_SECTIONS:
        sec = cfg.get(name) if isinstance(cfg.get(name), dict) else {}
        plain, secrets = {}, {}
        for k, v in sec.items():
            if k in SECRET_FIELDS.get(name, ()) or (name == "http" and k == "secrets"):
                continue
            plain[k] = v
        for k in SECRET_FIELDS.get(name, ()):
            if k in sec:
                secrets[k] = _mask_val(sec.get(k))
        if name == "http" and isinstance(sec.get("secrets"), dict):
            for k, v in sec["secrets"].items():
                secrets["secrets." + str(k)] = _mask_val(v)
        out["sections"][name] = {"fields": plain, "secrets": secrets}
    env = cfg.get("env")
    if not isinstance(env, dict):
        env = (cfg.get("agent") or {}).get("env")
    if isinstance(env, dict):
        out["env"] = [{"name": str(k), **_mask_val(v)} for k, v in sorted(env.items())]
    out["env_plain_names"] = [e["name"] for e in out["env"]]
    return out


def _js_integ_save(self, payload):
    """Сохранить секции/секреты/env из UI в config.json.

    payload = {"sections": {name: {"fields": {...}, "secrets": {k: value}}},
               "env": [{"name":..,"value":..}], "env_remove": [names]}
    Правила: пустое значение секрета = не менять; неизвестные поля отбрасываются;
    env: value=="" -> удалить переменную; name не по regex -> ошибка.
    """
    from api_core import save_config
    if not isinstance(payload, dict):
        return {"ok": False, "message": "пустой payload"}
    cfg = self.svc.cfg
    changed, dropped = [], []

    secs = payload.get("sections") or {}
    if isinstance(secs, dict):
        for name in INTEG_SECTIONS:
            inc = secs.get(name)
            if not isinstance(inc, dict):
                continue
            sec = dict(cfg.get(name)) if isinstance(cfg.get(name), dict) else {}
            fields = inc.get("fields") or {}
            if isinstance(fields, dict):
                for k, v in fields.items():
                    if k not in ALLOWED_FIELDS.get(name, ()):
                        dropped.append("%s.%s" % (name, k))
                        continue
                    if v in (None, "", [], {}):
                        sec.pop(k, None)
                    else:
                        sec[k] = v
            secrets = inc.get("secrets") or {}
            if isinstance(secrets, dict):
                for k, v in secrets.items():
                    if v in (None, ""):
                        continue          # «не менять» — маска в UI
                    if str(k).startswith("secrets."):
                        real = str(k)[len("secrets."):]
                        sub = dict(sec.get("secrets") or {})
                        sub[real] = str(v)
                        sec["secrets"] = sub
                    elif k in SECRET_FIELDS.get(name, ()):
                        sec[str(k)] = str(v)
                    else:
                        dropped.append("%s.%s" % (name, k))
            cfg[name] = sec
            changed.append(name)

    # env: пишем целиком (UI показывает полный список), пустое значение = удалить
    env_in = payload.get("env")
    if isinstance(env_in, list):
        cur = dict(cfg.get("env")) if isinstance(cfg.get("env"), dict) else {}
        bad = []
        for item in env_in:
            if not isinstance(item, dict):
                continue
            nm = str(item.get("name") or "").strip()
            vl = item.get("value")
            if not nm:
                continue
            if not ENV_NAME_RE.match(nm):
                bad.append(nm)
                continue
            if vl in (None, ""):
                cur.pop(nm, None)
            else:
                cur[nm] = str(vl)
        for nm in (payload.get("env_remove") or []):
            cur.pop(str(nm), None)
        cfg["env"] = cur
        changed.append("env")
        if bad:
            return {"ok": False, "config_path": "", "changed": changed,
                    "message": "некорректные имена переменных: " + ", ".join(bad[:5])}
    if dropped:
        # молча не выбрасываем: пусть человек увидит, что UI не умеет такие поля
        self.svc.log("integ_save: dropped fields: %s" % ",".join(dropped[:10]), "WARN")
    try:
        path = save_config(cfg, self.svc.cfg_path)
    except OSError as e:
        return {"ok": False, "message": "не удалось сохранить: %s" % e}
    self.svc.log("integ_save: updated %s" % ",".join(changed))
    return {"ok": True, "changed": changed, "dropped": dropped,
            "config_path": str(path)}


def _short(x, n=300):
    s = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + "…"


def _js_integ_test(self, target):
    """Проверка соединения: aihive | jira | zabbix | itcrm. Без секретов в ответе."""
    import urllib.parse as _up
    cfg = self.svc.cfg or {}
    target = str(target or "").lower()
    try:
        if target in ("", "aihive", "api"):
            r = self.svc.test_connection()
            return {"ok": bool(r.get("ok")), "target": "aihive",
                    "message": r.get("message", ""), "count": r.get("count")}

        from hive_agent.tools import http_tools as H
        from hive_agent import AgentConfig
        acfg = AgentConfig.from_dict(cfg)
        ctx = {"cfg": acfg, "args": {}}

        if target == "jira":
            sec = H._section(ctx, "jira")
            base = (sec.get("base_url") or sec.get("url") or "").rstrip("/")
            if not base:
                return {"ok": False, "target": "jira",
                        "message": "не заполнен jira.base_url (например https://jira.company.ru)"}
            headers = {"Accept": "application/json"}
            if sec.get("token") or sec.get("pat"):
                headers["Authorization"] = "Bearer {{%s}}" % (
                    "jira_token" if sec.get("token") else "jira_pat")
            elif sec.get("username") and sec.get("password"):
                headers["Authorization"] = "Basic {{jira_basic_b64}}"
            r = H._request(ctx, "GET", base + "/rest/api/2/serverInfo",
                           headers=headers, timeout=sec.get("timeout") or 15)
            data = r.get("json") or {}
            who = ""
            if r["status"] < 400:
                return {"ok": True, "target": "jira",
                        "message": "Jira %s (%s); базовый доступ есть" % (
                            data.get("version", "?"), data.get("deploymentType", "?")),
                        "version": data.get("version")}
            return {"ok": False, "target": "jira",
                    "message": "Jira HTTP %s: %s" % (r["status"], _short(data, 200))}

        if target == "zabbix":
            sec = H._section(ctx, "zabbix")
            url = (sec.get("url") or sec.get("api_url") or "").strip()
            if not url:
                return {"ok": False, "target": "zabbix",
                        "message": "не заполнен zabbix.url (…/api_jsonrpc.php)"}
            auth = None
            try:
                auth = _zabbix_auth_for_test(ctx, sec)
            except Exception as e:
                return {"ok": False, "target": "zabbix", "message": _short(str(e), 300)}
            body = {"jsonrpc": "2.0", "method": "apiinfo.version", "params": [], "id": 1}
            headers = {"Content-Type": "application/json"}
            if auth:
                if auth["auth_mode"] == "bearer":
                    headers["Authorization"] = "Bearer " + auth["value"]
                else:
                    body["auth"] = auth["value"]
                    if auth["auth_mode"] == "header":
                        headers["Authorization"] = "Bearer " + auth["value"]
            else:
                return {"ok": False, "target": "zabbix",
                        "message": "не задан ни api_token, ни session_token, ни user+password"}
            r = H._request(ctx, "POST", url, headers=headers, json_body=body,
                           timeout=sec.get("timeout") or 15)
            data = r.get("json") or {}
            if isinstance(data.get("result"), (str, int, float)) and r["status"] < 400:
                mode = auth["mode"]
                extra = ""
                if mode == "session_token":
                    extra = (" — используется сессия, выданная человеком (2FA прошёл "
                             "он); при истечении вставьте новый токен в панель")
                return {"ok": True, "target": "zabbix",
                        "message": "Zabbix API %s, доступ через %s%s" % (data["result"], mode, extra),
                        "version": str(data["result"])}
            errm = (data.get("error") or {}).get("message") if isinstance(data, dict) else ""
            return {"ok": False, "target": "zabbix",
                    "message": "Zabbix HTTP %s %s" % (r["status"], _short(errm or data, 250))}

        if target == "itcrm":
            sec = H._section(ctx, "itcrm")
            base = (sec.get("base_url") or sec.get("url") or "").rstrip("/")
            if not base:
                return {"ok": False, "target": "itcrm",
                        "message": "не заполнен itcrm.base_url (swagger ещё не выдан)"}
            headers = dict(sec.get("headers") or {})
            if sec.get("token"):
                headers.setdefault("Authorization", "Bearer {{itcrm_token}}")
            r = H._request(ctx, "GET", base + "/", headers=headers,
                           timeout=sec.get("timeout") or 15)
            return {"ok": r["status"] < 500, "target": "itcrm",
                    "message": "ITCRM ответил HTTP %s (swagger ещё не выдан — "
                               "проверка доступна только до корня)" % r["status"],
                    "status": r["status"]}
        if target == "confluence":
            from hive_agent.tools import confluence_tools as CF
            cfgc, e = CF._cf_base(ctx)
            if e:
                return {"ok": False, "target": "confluence",
                        "message": json.loads(e)["error"]}
            url = cfgc["base"] + CF.api_prefix(cfgc["sec"]) + "/space?limit=1"
            r = H._request(ctx, "GET", url, headers=dict(cfgc["auth"]) | {"Accept": "application/json"},
                           ssl_section="confluence", timeout=cfgc["sec"].get("timeout") or 15)
            body = r.get("json") or {}
            results = body.get("results") if isinstance(body, dict) else None
            if r["status"] == 200 and isinstance(results, list):
                return {"ok": True, "target": "confluence",
                        "message": "Confluence доступен; доступных пространств видно %d "
                                   "(пример: %s). %s" % (
                                       len(results),
                                       (results[0].get("key") if results else "?"),
                                       (cfgc["notes"] or [""])[0]),
                        "spaces": [x.get("key") for x in results[:10]]}
            return {"ok": False, "target": "confluence",
                    "message": "Confluence HTTP %s: %s (%s)" % (
                        r["status"], str(body)[:200], (cfgc["notes"] or [""])[0])}
        return {"ok": False, "message": "неизвестная цель: %s" % target}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "target": target,
                "message": "%s: %s" % (type(e).__name__, _short(str(e), 300))}


def _zabbix_auth_for_test(ctx, sec):
    """Повторяет приоритет http_api_tools._zabbix_login (без сетевой части)."""
    from hive_agent.tools import http_api_tools as A
    try:
        return A._zabbix_login(ctx, sec)
    except Exception:
        if sec.get("api_token"):
            return {"mode": "api_token", "value": str(sec["api_token"]),
                    "auth_mode": str(sec.get("auth_mode") or "body")}
        if sec.get("session_token"):
            return {"mode": "session_token", "value": str(sec["session_token"]),
                    "auth_mode": str(sec.get("auth_mode") or "body")}
        raise


def _js_integ_open_portal(self, target):
    """Открыть портал в браузере: логин (и 2FA) проходит ЧЕЛОВЕК, сам."""
    import webbrowser
    cfg = self.svc.cfg or {}
    sec = cfg.get(target) if isinstance(cfg.get(target), dict) else {}
    url = str(sec.get("url") or sec.get("base_url") or sec.get("api_url") or "").strip()
    if target == "zabbix" and url.endswith("api_jsonrpc.php"):
        url = url[: -len("api_jsonrpc.php")]
    if not url.lower().startswith(("http://", "https://")):
        return {"ok": False, "message": "url не заполнен или не http(s)"}
    try:
        webbrowser.open(url)
        return {"ok": True, "message": "открыл в браузере: авторизуйтесь сами (2FA — "
                                       "ваше подтверждение), затем скопируйте токен в поле"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)}



def _js_agent_pick_workdirs(self):
    """Диалог выбора каталогов (pywebview). Пустой список при отмене."""
    try:
        import webview
        win = webview.windows[0] if webview.windows else None
        if win is None:
            return {"ok": False, "paths": []}
        res = win.create_file_dialog(_dialog_kind("FOLDER"), allow_multiple=True)
        paths = []
        for p in (res or []):
            rp = os.path.realpath(p)
            if rp not in paths:
                paths.append(rp)
        return {"ok": True, "paths": paths}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "paths": [], "message": str(e)}


def _js_agent_models(self):
    """v0.3.0 (f89fbdcb): GET /v1/models с ТОКОМ ПОЛЬЗОВАТЕЛЯ -> список моделей для
    выпадающего списка (запрос делает сам клиент, как предложил человек).
    Секреты наружу не отдаются."""
    try:
        r = self.svc.list_models()
        # 0.6.1 (079a96cf R1): аддитивно "default" (модель по умолчанию),
        # старые ключи ok/models/message НЕ тронуты (контракт v0.3.0).
        dfl = ""
        try:
            cfg = self.svc.cfg or {}
            dfl = (cfg.get("agent") or {}).get("model") \
                or cfg.get("chat_model", "")
        except Exception:  # noqa: BLE001
            dfl = ""
        return {"ok": bool(r.get("ok")), "models": _kg156_models_obj(r.get("models")),  # 0.8.2 r218: объекты {id,vision}
                "message": r.get("message", ""), "default": dfl}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "models": [], "message": str(e)}


def _needs_confirm_dyn(name):
    """v0.3.2: отметка «нужно подтверждение» из политики инструментов (write-операции)."""
    if name == "run_python_script":
        return True
    try:
        from hive_agent.tools import http_api_tools as _ext
        return _ext.confirm_marks().get(name, "") != ""
    except Exception:
        return False


def _confirm_scope(name):
    """always — спросит всегда; write — только запись (read тихо)."""
    if name == "run_python_script":
        return "always"
    try:
        from hive_agent.tools import http_api_tools as _ext
        return _ext.confirm_marks().get(name, "")
    except Exception:
        return ""


def _js_agent_tools(self):
    """v0.3.0 (f89fbdcb): список инструментов агента для UI (имя+описание+отметка).
    Источник — реестр пакета hive_agent (tools.json), не хардкод."""
    if not _ensure_agent():
        return {"ok": False, "tools": [], "message": AGENT_IMPORT_ERROR}
    try:
        from hive_agent import tools as _t
        schemas, _callables = _t.registry()
        cfg = (self.svc.cfg or {}).get("agent") or {}
        allowed = cfg.get("tools_allowed") or []
        out = []
        for s in schemas:
            f = s.get("function") or {}
            name = f.get("name", "")
            out.append({"name": name,
                        "description": (f.get("description") or "").strip(),
                        "enabled": (not allowed) or (name in allowed),
                        "needs_confirm": (name == "run_python_script") or _needs_confirm_dyn(name),
                        "confirm_scope": _confirm_scope(name)})
        out.sort(key=lambda x: x["name"])
        return {"ok": True, "tools": out, "total": len(out)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "tools": [], "message": str(e)}


def _js_save_text_file(self, text, suggested="hive_text.txt"):
    """Сохранить текст через диалог «Сохранить как» (лента агента, ответ ИИ).

    Только текст; бинарники тут не нужны. Возвращает {ok, saved|message}.
    """
    try:
        import webview
        win = webview.windows[0] if webview.windows else None
        if win is None:
            return {"ok": False, "message": "нет окна"}
        res = win.create_file_dialog(_dialog_kind("SAVE"),
                                     save_filename=str(suggested or "text.txt"),
                                     file_types=("Text (*.txt)",))
        if not res:
            return {"ok": True, "saved": None, "message": "отменено"}
        path = res if isinstance(res, str) else res[0]
        data = "" if text is None else str(text)
        # UTF-8 с BOM: человек открывает в Блокноте/Excel на Windows — без BOM
        # кириллица в старых сборках «Блокнота» отображалась кракозябрами.
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write(data)
        self.svc.log("save_text_file: %s (%d симв.)" % (path, len(data)))
        return {"ok": True, "saved": str(path), "chars": len(data)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": "%s: %s" % (type(e).__name__, e)}



# --------------------------------------------------------------------------- #
# v0.5.0 (199251a8): UI-мост (S2/S7). Тонкий JSON-обвязочный слой над
# kg_settings.SettingsService (черновик+save) и tools_pipeline (pending-гейт
# человека). Валидация/атомарность — в сервисах v05_dev (test_settings_v2.py,
# 60 PASS; test_tools_pipeline*.py). Секреты наружу не уходят (маски).
# self = AgentService (install() навешивает функции на JsApi).
# --------------------------------------------------------------------------- #

def _v05_db_path(self):
    """Путь sqlite клиента (db.path из config.json), по образцу _db_path(cfg).

    0.9.4 ФИКС-B (HR 1ffb7aa0 «задачи не сохраняются»): раньше очередь читала
    ТОЛЬКО db.path; его никто не писал (set_sqlite_path сохранял
    agent.sqlite_path) -> задачи попадали в дефолтный hive.db у config.json,
    а db_init создавал БД по пути из поля UI. Теперь: db.path приоритет,
    fallback agent.sqlite_path (legacy), затем дефолт.
    """
    cfg = self.svc.cfg or {}
    db = cfg.get("db")
    p = ""
    if isinstance(db, dict) and str(db.get("path") or "").strip():
        p = db.get("path")
    else:
        # legacy-ключ, писавшийся настройками до 0.9.4
        legacy = (cfg.get("agent") or {}).get("sqlite_path", "")
        p = str(legacy or "").strip() or "hive.db"
    if not os.path.isabs(p):
        # ka_g28_anchor (key_alfa rest#16, G28): в frozen exe __file__ = sys._MEIPASS
        # (PyInstaller temp) -> UI-задачи уходили в temp\hive.db, а движок
        # (_m1_anchor_dir -> каталог exe) читает ДРУГУЮ БД. Якорь = как у движка.
        base = _v05_cfg_dir(self) or _m1_anchor_dir()
        p = os.path.join(str(base), p)
    return p


def _v05_cfg_dir(self):
    """Каталог config.json, НЕ завися от типа self.

    install() навешивает _js_* на класс JsApi, поэтому внутри _js_* self = JsApi,
    а _cfg_dir() определён только у AgentService. Берём путь конфига у сервиса
    (тот же приём, что уже работает в settings_*); необязательный фолбэк на
    _cfg_dir() — через getattr, без предположений о типе self.

    (alfa rest343: патч A2 key_gemma, mailbox #1343; P1 из #1339, подтверждён bravo #1347)
    """
    try:
        cfg_path = getattr(self.svc, "cfg_path", None)
        if cfg_path:
            d = os.path.dirname(os.path.abspath(str(cfg_path)))
            if os.path.isdir(d):
                return d
    except Exception:  # noqa: BLE001
        pass
    getter = getattr(self, "_cfg_dir", None)     # есть только у AgentService
    if callable(getter):
        try:
            d = getter()
            if d and os.path.isdir(str(d)):
                return str(d)
        except Exception:  # noqa: BLE001
            pass
    return None


def _v05_cache(self):
    """Кэш сервисов UI-моста. ВАЖНО: в реальном клиенте install() навешивает _js_*
    на JsApi (self = JsApi, .svc = Service), а AgentService живёт в service.agent.
    Кэш — на AgentService (создаём лениво, если install() ещё не создал)."""
    a = getattr(self.svc, "agent", None)
    if a is None:
        a = AgentService(self.svc)
        try:
            self.svc.agent = a
        except Exception:  # noqa: BLE001
            pass
    if not hasattr(a, "_ui_v05"):
        a._ui_v05 = {}
    return a._ui_v05


def _v05_models(self):
    """Список моделей API (кэш): GET /v1/models с токеном пользователя."""
    models = _v05_cache(self).get("models")
    if models is None:
        try:
            r = self.svc.list_models()
            models = _kg156_norm(r.get("models")) if r.get("ok") else []
        except Exception:  # noqa: BLE001
            models = []
        _v05_cache(self)["models"] = models
    return models


def _v05_settings_svc(self):
    """Ленивый SettingsService (kg_settings). Черновик (overrides) живёт в нём
    до save()/repair — кэш НЕ сбрасывается при apply (иначе правки потеряны)."""
    svc = _v05_cache(self).get("settings")
    if svc is not None:
        return svc
    ks = _v05_import("kg_settings")
    cfg = self.svc.cfg or {}
    workdirs = list((cfg.get("agent") or {}).get("workdirs") or [])
    core = []
    try:
        if _ensure_agent():
            from hive_agent import tools as _t
            core = sorted({((s or {}).get("function") or {}).get("name", "")
                           for s in _t.registry()[0]})
    except Exception:  # noqa: BLE001
        core = []
    tp_rows = []
    try:
        tp = _v05_import("tools_pipeline")
        r = json.loads(tp.pending_list(_v05_tools_ctx(self), {}))
        tp_rows = r.get("items") or []
    except Exception:  # noqa: BLE001
        tp_rows = []
    #0.7.1(HR85a31beb N5): раньше при запуске exe без --config cfg_path был None,
    # SettingsService получал пустую строку и «Починить config.json»/«Сохранить»
    # падали FileNotFoundError (.cfg_*.tmp -> ''). Резолвим дефолтный путь
    # (та же portable-логика api_core, по которой load_config читал конфиг на старте).
    cfg_path = str(getattr(self.svc, "cfg_path", "") or "")
    if not cfg_path:
        try:
            from api_core import config_path as _cp
            cfg_path = str(_cp())
        except Exception:  # noqa: BLE001
            cfg_path = ""
    svc = ks.SettingsService(
        cfg_path,
        workdirs_root=(workdirs[0] if workdirs else None),
        available_models=_v05_models(self),
        core_tools=core,
        pending_tools=tp_rows,
    )
    _v05_cache(self)["settings"] = svc
    return svc


def _v05_app_root(self):
    """Корень портативного пакета для tools_draft/plugins.

    frozen = каталог exe (portable, НЕ _MEIPASS — данные должны пережить
    закрытие клиента; семантика = v05_dev/kg_paths.app_dir()); dev = каталог
    клиента (рядом с agent_tab.py). (alfa rest343, P2 из key_gemma #1346 /
    bravo #1347: в exe app_root=dirname(__file__)=_MEIPASS, tools_draft и
    plugins писались в TEMP и исчезали после закрытия hive.)
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _v05_tools_ctx(self):
    """ctx для tools_pipeline (dict: app_root + db_path)."""
    return {"app_root": _v05_app_root(self),
            "db_path": _v05_db_path(self)}


def _js_settings_view(self):
    """Экран «Настройки»: весь view за один вызов (маски, черновик, modes)."""
    try:
        svc = _v05_settings_svc(self)
        v = svc.get_view()
        v["models"]["available"] = _v05_models(self)
        v["models_cache_ok"] = bool(_v05_models(self))
        return {"ok": True, "view": v}
    except Exception as e:  # noqa: BLE001
        # v0.5.3 (HTQ fc3aa491): раньше UI при ЛЮБОЙ ошибке дописывал «каталог v05_dev
        # не найден» — ложный след. Различаем kind=import (нет v05_dev) и kind=backend;
        # traceback в консоль — ошибка больше не невидимая.
        kind = "import" if isinstance(e, ImportError) else "backend"
        try:
            import traceback
            traceback.print_exc()
        except Exception:
            pass
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                "kind": kind, "v05_available": kind == "import"}


def _js_settings_apply(self, payload=None):
    """Черновик (apply_payload): валидация + атомарный откат; config.json
    НЕ трогаем. Пустое значение в UI = «не менять» (семантика v0.3.1)."""
    try:
        svc = _v05_settings_svc(self)
        payload = payload if isinstance(payload, dict) else {}
        res = svc.apply_payload(payload)
        return {"ok": True, "applied": res.get("changed", []),
                "skipped": res.get("skipped", []),
                "dirty": sorted(svc.overrides.keys())}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_settings_save(self):
    """ЯВНОЕ сохранение черновика в config.json (атомарно, config.json.bak_<ts>)."""
    try:
        svc = _v05_settings_svc(self)
        res = svc.save()
        self.svc.cfg = dict(svc.cfg or {})
        _v05_cache(self).pop("settings", None)   # перечитать view со свежего файла
        self.svc.log("settings save: %s" % (res.get("keys") or res.get("reason", "")))
        return {"ok": True, "saved": bool(res.get("saved")),
                "keys": res.get("keys", []), "reason": res.get("reason", ""),
                "config_path": res.get("config_path", "")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_settings_repair(self):
    """Аварийная починка config.json (битый JSON -> читаемый + сохранение)."""
    try:
        svc = _v05_settings_svc(self)
        res = svc.repair_and_save()
        self.svc.cfg = dict(svc.cfg or {})
        _v05_cache(self).pop("settings", None)
        self.svc.log("settings repair: %s" % (res.get("fixes") or res.get("reason", "")))
        return {"ok": True, "repaired": bool(res.get("repaired")),
                "fixes": res.get("fixes", []), "reason": res.get("reason", "")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_tools_pending(self):
    """Список инструментов-кандидатов (tool_draft->selftest->propose)."""
    try:
        tp = _v05_import("tools_pipeline")
        return json.loads(tp.pending_list(_v05_tools_ctx(self), {}))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_tools_approve(self, name, note=""):
    """ОДОБРЕНИЕ человека: sha256-гейт + копия в plugins/ + status='approved'."""
    try:
        tp = _v05_import("tools_pipeline")
        return json.loads(tp.approve_tool(_v05_tools_ctx(self),
                                          {"name": name, "note": note or "одобрено в UI"}))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_tools_reject(self, name, note=""):
    """ОТКАЗ человека: status='rejected', файл не публикуется в plugins/."""
    try:
        tp = _v05_import("tools_pipeline")
        return json.loads(tp.reject_tool(_v05_tools_ctx(self),
                                         {"name": name, "note": note or "отклонено в UI"}))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_tools_revoke(self, name, note=""):
    """ОТЗЫВ человека: активный инструмент выключается (файл убирается из plugins/)."""
    try:
        tp = _v05_import("tools_pipeline")
        return json.loads(tp.revoke_tool(_v05_tools_ctx(self),
                                         {"name": name, "note": note or "отозвано в UI"}))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# --------------------------------------------------------------------------- #
# v0.5.2 (1f2e9eab): экран «Задачи» (п.5 приёмки 199251a8) — очередь задач с
# выбором уровня, история действий агента, вопрос/ответ и ПОДТВЕРЖДЕНИЕ ЗАКРЫТИЯ
# человеком. Мост тонкий: вся логика в v05_dev/kg_queue.py (Queue), здесь только
# JSON-обвязка и человекочитаемые ошибки (не трейсбеки).
# Таблицы очереди поднимает Store.__init__ (bootstrap v2-схем, коммит bdabe23):
# до него в базе клиента task_queue не было вовсе, и экран был бы пуст всегда.
# ВАЖНО (механика UI-моста): self = JsApi (install() навешивает _js_* на JsApi),
# кэш-хост — AgentService (см. _v05_cache), каталог v05_dev — только через
# _v05_import, БД — через _v05_db_path.
# --------------------------------------------------------------------------- #

TASK_LEVELS = ("basic", "mid", "high")
# алиасы = kg_settings.MODE_ALIASES (вторую шкалу имён плодить нельзя)
_TASK_LEVEL_ALIAS = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}


def _js_db_init(self, sqlite_path=None, sub_db_path=None, extra_db_path=None):  # 3DB-096
    """0.9.6 (d7152571 P0-H2): «Инициализировать БД» — создать ТРИ БД со всеми
    схемам: основную (main), БД воркеров (workers; суб-БД саб-агентов
    0.9.0 P1 -> rename sub_db -> workers.sqlite) и БД доп-агентов (extra, доп-рой).
    и доп-агентов (extra, доп-рой extra_team).

    Логика: путь из UI (или текущий db.path) -> каталог создаётся, если нет ->
    backup существующего файла (bak_<ts>) -> Store (schema.sql + v2 + v4) на
    основную и суб-БД -> сохраняем пути в config-черновик (НЕ в config.json:
    это делает «Сохранить», как у всех полей настроек).
    """
    import os as _os
    import sqlite3 as _sqlite3
    import shutil as _shutil
    import datetime as _dt
    try:
        cfg = self.svc.cfg or {}
        db = cfg.get("db")
        main_path = (sqlite_path or "").strip().strip('"') or (
            db.get("path") if isinstance(db, dict) else "") or "hive.db"
        if not _os.path.isabs(main_path):
            # ka_g28_anchor (key_alfa rest#16, G28): для относительного "hive.db" dirname(abspath()) = CWD
            # процесса (в exe это может быть что угодно) -> якорь как у движка: _m1_anchor_dir().
            base = _v05_cfg_dir(self) or _m1_anchor_dir()
            main_path = _os.path.join(str(base), main_path)
        d = _os.path.dirname(main_path)
        if d and not _os.path.isdir(d):
            try:
                _os.makedirs(d, exist_ok=True)
            except Exception as ex:  # noqa: BLE001
                return {"ok": False, "error": "не создать каталог %s: %s" % (d, ex)}
        result = {"ok": True, "main_db": main_path, "backups": [], "sub_created": False}

        def _init_one(path):
            if _os.path.exists(path) and _os.path.getsize(path) > 0:
                ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                bak = "%s.bak_dbinit_%s" % (path, ts)
                _shutil.copy2(path, bak)
                result["backups"].append(bak)
            st = Store(path)
            try:
                st.conn.execute("SELECT COUNT(*) FROM sqlite_master")
            finally:
                st.close()
            return st

        _init_one(main_path)
        # ka_g27_dbinit_fact (G27-b): «Инициализировать БД» обязана вернуть ok=False,
        # если главная БД ФАКТИчески не создалась (раньше ok=True по факту «не упало»,
        # а файла нет — человек в логе видел db_init ok, задач в БД не появлялось).
        _fact_missing = []
        try:
            if not _os.path.exists(main_path) or _os.path.getsize(main_path) == 0:
                _fact_missing.append(main_path)
            for _p_g27b in (result.get("sub_db"), result.get("extra_db")):
                if _p_g27b and (not _os.path.exists(_p_g27b)
                                or _os.path.getsize(_p_g27b) == 0):
                    _fact_missing.append(str(_p_g27b))
        except Exception:  # noqa: BLE001
            pass
        if _fact_missing:
            return {"ok": False,
                    "error": "БД не создана по пути: %s (проверьте путь и права)"
                             % ", ".join(_fact_missing),
                    "main_db": main_path}

        # workers-БД (0.9.6 W3-F2 fix, key_bravo #1871): путь из UI или стандартный
        # <stem>_workers.sqlite. Legacy <stem>_sub.db НИКОГДА не создаём на запись:
        # migrate_dir_3db (ниже) переименует его в workers.sqlite, а stale-путь в
        # config стал бы_pointer на исчезнувший файл.
        sub_cfg = (sub_db_path or "").strip().strip('"') or (
            db.get("sub_path") if isinstance(db, dict) else "") or ""
        if sub_cfg:
            if not _os.path.isabs(sub_cfg):
                sub_cfg = _os.path.join(_os.path.dirname(main_path), sub_cfg)
            _init_one(sub_cfg)
            result["sub_created"] = True
            result["sub_db"] = sub_cfg
        else:
            try:
                from hive_agent.store import workers_db_path   # W3-F2: не subagents_db_path
                sub_auto = workers_db_path(main_path)
                if sub_auto != main_path:
                    _init_one(sub_auto)
                    result["sub_created"] = True
                    result["sub_db"] = sub_auto
            except Exception as ex:  # noqa: BLE001
                result["sub_error"] = "%s: %s" % (type(ex).__name__, ex)
        # 0.9.6 (d7152571 P0-H2 ['3DB-096']): ТРЕТЬЯ БД — доп-агенты (extra).
        # Путь из UI или стандартный <stem>_extra.db; создаётся со всеми схемами
        # (Store идемпотентно применяет schema.sql+v2+v4 к любому пути).
        try:
            extra_cfg = (extra_db_path or "").strip().strip('"') or (
                db.get("extra_path") if isinstance(db, dict) else "") or ""
            if not extra_cfg:
                from hive_agent.store import extraagents_db_path
                extra_cfg = extraagents_db_path(main_path)
            if extra_cfg and extra_cfg != main_path:
                if not _os.path.isabs(extra_cfg):
                    extra_cfg = _os.path.join(_os.path.dirname(main_path), extra_cfg)
                _init_one(extra_cfg)
                result["extra_created"] = True
                result["extra_db"] = extra_cfg
        except Exception as ex:  # noqa: BLE001
            result["extra_error"] = "%s: %s" % (type(ex).__name__, ex)
        # 0.9.6 (d7152571 P0-H2 ['3DB-096']): миграция sub_db -> workers.sqlite
        # при первом старте (0.9.0-0.9.5 -> 0.9.6); идемпотентный rename.
        try:
            from hive_agent.store import migrate_dir_3db
            mig = migrate_dir_3db(main_path)
            result["migrate_3db"] = mig
        except Exception as ex:  # noqa: BLE001
            result["migrate_error"] = "%s: %s" % (type(ex).__name__, ex)
        # 0.9.7 F2 (d7152571, жалоба 2 «задачи не записываются»): перед сменой
        # db.path делаем wal_checkpoint старых БД (main/workers/extra), иначе
        # незачекпоинченный -wal «прячет» свежие задачи от того, кто открывает
        # файл БД напрямую; и предупреждаем, если путь меняется (задачи старой
        # БД пропадают с доски — это не потеря данных, а переключение базы).
        try:
            _old_paths = []
            _db0 = cfg.get("db") if isinstance(cfg.get("db"), dict) else {}
            for _pk in ("path", "sub_path", "extra_path"):
                _p0 = str(_db0.get(_pk) or "").strip()
                if _p0 and _os.path.isabs(_p0) and _os.path.exists(_p0):
                    _old_paths.append(_p0)
            for _p0 in _old_paths:
                _con = _sqlite3.connect(_p0)
                try:
                    _con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    _con.close()
            if _old_paths:
                result["wal_checkpointed"] = _old_paths
        except Exception as _ex:  # noqa: BLE001
            result["wal_checkpoint_error"] = "%s: %s" % (type(_ex).__name__, _ex)
        try:
            _prev = (db.get("path") if isinstance(db, dict) else "") or ""
            from hive_agent.store import workers_db_path, extraagents_db_path
            _prev_workers = workers_db_path(_prev) if _prev and _os.path.isabs(_prev) and                 _os.path.exists(workers_db_path(_prev)) else None
        except Exception:  # noqa: BLE001
            _prev = ""
        if _prev and _os.path.abspath(str(_prev)) != _os.path.abspath(str(main_path)):
            result["db_path_changed_from"] = str(_prev)
            result["db_path_changed_hint"] = (
                "ПУТЬ БД ИЗМЕНИЛСЯ: задачи из прежней базы см. в старом "
                "файле SQLite; доска теперь показывает только новую базу.")

        # 0.9.4 ФИКС-B: путь БД должен СРАЗУ стать рабочим путём очереди,
        # иначе db_init создаст БД в одном месте, а задачи пойдут в дефолтный
        # hive.db у config.json (инцидент человека 27.12: 3 задачи «пропали»).
        try:
            cfg["db"] = dict(cfg.get("db") or {})
            cfg["db"]["path"] = main_path
            # 0.9.6 W3-F2 fix: пишем ФАКТИЧЕСКИЙ путь workers.sqlite (после
            # migrate_dir_3db rename _sub.db мог исчезнуть; stale-путы в config
            # = pointer на несуществующий файл -> пересоздание пустой БД).
            if result.get("sub_db"):
                cfg["db"]["sub_path"] = result["sub_db"]
            _mig = result.get("migrate_3db") or {}
            if isinstance(_mig, dict) and _mig.get("workers_db"):
                _wk = str(_mig["workers_db"])
                if (not result.get("sub_db")) or _os.path.abspath(str(result.get("sub_db"))) != _os.path.abspath(_wk):
                    cfg["db"]["sub_path"] = _wk
                    result["sub_db"] = _wk
            # 0.9.6 ['3DB-096']: третья БД — доп-агенты; путь сохраняем как
            # db.extra_path (зеркалит db.sub_path; движок/очередь читают из cfg).
            if result.get("extra_db"):
                cfg["db"]["extra_path"] = result["extra_db"]
            from api_core import save_config
            save_config(cfg, self.svc.cfg_path)
            self.svc.cfg = cfg
            # 0.9.6 (d7152571, P0-B key_alfa): сбросить снимок SettingsService,
            # иначе следующее «Сохранить» в «Настройках» затрёт свежий db.path.
            try:
                _v05_cache(self).pop("settings", None)
            except Exception:  # noqa: BLE001
                pass
            result["config_update"] = "db.path=" + main_path
        except Exception as ex:  # noqa: BLE001
            result["config_error"] = "%s: %s" % (type(ex).__name__, ex)
        # 0.9.8 G23 (0b330c39, патч key_alfa #2097): при смене db.path гасим
        # диспетчер и ПЕРЕСОЗДАЁМ его на новом пути. ВАЖНО: диспетчер живёт на
        # self.svc.agent._dispatcher (AgentService), а НЕ на self (JsApi) —
        # иначе no-op.
        try:
            _ag = getattr(self.svc, "agent", None)
            _d = getattr(_ag, "_dispatcher", None) if _ag is not None else None
            if _d is not None:
                try:
                    _d.stop()
                    self.svc.log("engine autostart: dispatcher stopped on db.path change")
                except Exception as _derr:  # noqa: BLE001
                    self.svc.log("engine stop on db.path change FAILED: %s" % _derr)
            if _ag is not None:
                _ag._dispatcher = None
                _ag._store = None
                _pl = getattr(_ag, "_store_pool", None)
                if _pl is not None:
                    try:
                        _pl.close()
                    except Exception:  # noqa: BLE001
                        pass
                    _ag._store_pool = None
                # ПЕРЕСОЗДАТЬ на новом пути, иначе задача останется wait до
                # перезапуска приложения (автозапуск был однократным в __init__):
                # ленивый _get_dispatcher возьмёт новый db.path.
                try:
                    _ag._get_dispatcher(dict(self.svc.cfg or {}))
                except Exception as _e2:  # noqa: BLE001
                    self.svc.log("engine restart on db.path change FAILED: %s" % _e2)
        except Exception:  # noqa: BLE001
            pass
        self.svc.log("db_init: main=%s sub=%s extra=%s (db.path сохранён в config)"
                     % (main_path, result.get("sub_db", "-"),
                        result.get("extra_db", "-")))
        return result
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _v05_queue(self):
    """(Queue, Store|None, db_path) для текущей БД клиента.

    Store создаётся лениво и кэшируется: именно его __init__ идемпотентно
    применяет schema_v2.sql + s4_schema.sql, поэтому само открытие экрана
    «Задачи» готовит таблицы очереди (для v1-баз пользователей 0.4.x/0.5.1).
    """
    kq = _v05_import("kg_queue")
    db = _v05_db_path(self)
    cache = _v05_cache(self)
    store = cache.get("store")
    if store is None or getattr(store, "db_path", None) != db:
        store = None
        cache["store_err"] = ""
        _ensure_agent()
        if Store is not None:
            try:
                store = Store(db)
            except Exception as e:  # noqa: BLE001
                cache["store_err"] = "%s: %s" % (type(e).__name__, e)
        else:
            cache["store_err"] = "hive_agent недоступен: %s" % (AGENT_IMPORT_ERROR or "")
        cache["store"] = store
    return kq.Queue(db), store, db


def _v05_task_id(task_id):
    try:
        return int(task_id)
    except (TypeError, ValueError):
        raise ValueError("task_id должен быть числом, получено %r" % (task_id,)) from None


def _engine_state(self):
    """0.9.8 S3 (0b330c39): состояние движка для вкладки «Задачи».

    up: диспетчер жив (self = AgentService); running/queued/max_parallel — из
    snapshot диспетчера (контракт Б.1.2); error — причина, если движок не поднят
    (или «disabled», если очередь выключена engine.queue=false).
    """
    try:
        ag = getattr(self, "svc", None)
        ag = getattr(ag, "agent", None) if ag is not None else None
        svc_cfg = getattr(self.svc, "cfg", None) or {}
        try:
            _qon = bool(_m2_queue_enabled(svc_cfg, svc_cfg) and HAVE_AGENT)
        except Exception:  # noqa: BLE001
            _qon = False
        if not _qon:
            return {"up": False, "mode": "disabled",
                    "error": "очередь выключена (engine.queue=false)"}
        if ag is None or getattr(ag, "_dispatcher", None) is None:
            return {"up": False, "mode": "off",
                    "error": "движок не запущен (кнопка «Запустить движок»)"}
        snap = {}
        try:
            snap = ag._dispatcher.snapshot() or {}
        except Exception:  # noqa: BLE001
            snap = {}
        return {"up": True, "mode": "on",
                "running": int(snap.get("running", 0) or 0),
                "queued": int(snap.get("queued", 0) or 0),
                "max_parallel": int(snap.get("max_parallel", 0) or 0)}
    except Exception as e:  # noqa: BLE001
        return {"up": False, "mode": "error", "error": "%s: %s" % (type(e).__name__, e)}


def _js_engine_start(self):
    """0.9.8 S3 (0b330c39): кнопка «Запустить движок» — поднять диспетчер.

    Идемпотентно: если движок уже поднят — ok. Очередь выключена -> отказ
    с подсказкой. Никаких новых задач не создаёт.
    """
    try:
        ag = getattr(self.svc, "agent", None)
        if ag is None:
            return {"ok": False, "error": "агент-модуль не инициализирован"}
        svc_cfg = dict(getattr(self.svc, "cfg", None) or {})
        try:
            _qon = bool(_m2_queue_enabled(svc_cfg, svc_cfg) and HAVE_AGENT)
        except Exception:  # noqa: BLE001
            _qon = False
        if not _qon:
            return {"ok": False,
                    "error": "очередь выключена (engine.queue=false): движок не нужен"}
        if getattr(ag, "_dispatcher", None) is not None:
            return {"ok": True, "up": True, "already": True}
        disp, msg = ag._get_dispatcher(svc_cfg)
        up = disp is not None
        return {"ok": bool(up), "up": bool(up),
                "error": (None if up else (msg or "не удалось поднять движок"))}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_task_view(self):
    """Доска задач + вопросы человека + состояние сна — одним вызовом."""
    try:
        q, store, _db = _v05_queue(self)
        sleep = {}
        if store is not None:
            try:
                rows = store.query_all(
                    "SELECT sleeping, wake_at, need_work, reason FROM sleep_state WHERE id=1")
                sleep = rows[0] if rows else {}
            except Exception:  # noqa: BLE001
                sleep = {}
        running = False
        agent = getattr(self.svc, "agent", None)
        getter = getattr(agent, "status", None)
        if callable(getter):
            try:
                running = bool(getter().get("running"))
            except Exception:  # noqa: BLE001
                running = False
        return {"ok": True, "board": _v061_board(q), "questions": q.pending_questions(),
                "sleep": sleep, "levels": list(TASK_LEVELS),
                "has_open_work": q.has_open_work(), "agent_running": running,
                "store_err": _v05_cache(self).get("store_err", ""),
                "engine": _engine_state(self)}   # 0.9.8 S3 (индикатор движка)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                "v05_available": False}


def _js_task_create(self, payload=None):
    """Поставить задачу в очередь с выбором уровня работы агента (п.5 ТЗ)."""
    try:
        q, _store, _db = _v05_queue(self)
        p = payload if isinstance(payload, dict) else {}
        title = str(p.get("title") or "").strip()
        prompt = str(p.get("prompt") or "").strip()
        if not title or not prompt:
            return {"ok": False, "error": "нужны название и текст задачи"}
        level = _TASK_LEVEL_ALIAS.get(str(p.get("level") or "basic").strip().lower())
        if level is None:
            return {"ok": False, "error": "уровень должен быть одним из %s" % (list(TASK_LEVELS),)}
        raw_prio = p.get("priority")
        try:
            priority = 5 if raw_prio in (None, "") else int(raw_prio)
        except (TypeError, ValueError):
            return {"ok": False, "error": "приоритет должен быть целым числом"}
        sched = str(p.get("scheduled_at") or "").strip() or None
        opts = p.get("level_opts") if isinstance(p.get("level_opts"), dict) else {}

        def _num(key, as_float=False):
            v = p.get(key)
            if v in (None, ""):
                return None
            try:
                return float(v) if as_float else int(v)
            except (TypeError, ValueError):
                raise ValueError("%s должен быть числом" % key) from None

        # 0.9.13 C (r287-уточнение, rest#9): fold свежих настроек UI в level_opts —
        # зеркально agent_start (agent_api L671-691). Живой диспетчер-синглтон
        # рождён на старте exe ДО «Сохранить» (respawn только при смене db.path):
        # без свёртки задача уходит с wd=[] -> PathGuard блокирует файловые
        # инструменты = «агент не может выполнить задачу» (стенд 28.12).
        # Прецедент чтения свежего cfg в task_create уже есть: B1-блок ниже.
        try:
            _c_cfg = getattr(self.svc, "cfg", None) or {}
            _c_wd = [str(x).strip() for x in
                     ((_c_cfg.get("agent") or {}).get("workdirs") or [])
                     if str(x).strip()]
            _c_model = (str(_c_cfg.get("chat_model") or "").strip()
                        or str(_c_cfg.get("model") or "").strip()
                        or str(((_c_cfg.get("agent") or {}).get("model") or "")).strip())
            if _c_wd and not (opts.get("workdirs") or []):
                opts["workdirs"] = _c_wd
            if _c_model and not any(str(v or "").strip()
                                    for v in (opts.get("models") or {}).values()):
                _c_m = dict(opts.get("models") or {})
                _c_m["agent"] = _c_model
                opts["models"] = _c_m
        except Exception:  # noqa: BLE001 — fold не должен ломать постановку
            pass
        tid = q.enqueue(title, prompt, level=level, priority=priority, scheduled_at=sched,
                        level_opts=opts, max_cost_rub=_num("max_cost_rub", True),
                        max_minutes=_num("max_minutes"))
        # 0.9.12 B1 (22ab0636, ответ человека 61c923bf): level_opts.models пуст И
        # чат-модель в config не задана -> задача молча уйдёт на default. Контракт C2:
        # {ok:true, id, warning:"модель не выбрана — будет default"}.
        _b1_warn = ""
        try:
            _b1_models = (opts.get("models") or {}) if isinstance(opts, dict) else {}
            if not any(str(v or "").strip() for v in _b1_models.values()):
                _b1_cfg = getattr(self.svc, "cfg", None) or {}
                _b1_chat = (str(_b1_cfg.get("model") or "").strip() or
                            str((_b1_cfg.get("agent") or {}).get("model") or "").strip())
                if not _b1_chat:
                    _b1_warn = "модель не выбрана — будет default"
        except Exception:  # noqa: BLE001 — warning не должен ломать постановку
            _b1_warn = ""
        _b1_res = {"ok": True, "id": tid, "level": level, "priority": priority}
        if _b1_warn:
            _b1_res["warning"] = _b1_warn
        return _b1_res
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_task_history(self, task_id, limit=100):
    """История действий агента по задаче (task_runs; payload распаковываем из JSON)."""
    try:
        q, _store, _db = _v05_queue(self)
        tid = _v05_task_id(task_id)
        try:
            n = int(limit) if limit not in (None, "") else 100
        except (TypeError, ValueError):
            n = 100
        items = []
        for row in q.history(tid, limit=n):
            payload = row.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:  # noqa: BLE001
                    pass
            d = dict(row)
            d["payload"] = payload
            items.append(d)
        # 0.9.12 A3 (22ab0636): «История» = лента сессии, а не JSON-дамп task_runs.
        # Контракт C1 для ui/agent.js::showTaskHistory:
        #   messages:[{role,content,step,created_at}],
        #   tool_events:[{name,ok,result,latency_ms,ts}]
        # Толерантно: старый kg_queue без session_feed -> пустые массивы, UI откатится
        # на прежний рендер system-событий (экран не падает).
        _feed = {}
        try:
            if hasattr(q, "session_feed"):
                _feed = q.session_feed(tid, limit=n) or {}
        except Exception:  # noqa: BLE001
            _feed = {}
        return {"ok": True, "items": items, "task_id": tid,
                "session_id": _feed.get("session_id"),
                "messages": _feed.get("messages") or [],
                "tool_events": _feed.get("tool_events") or []}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "items": []}


def _js_task_answer(self, request_id, answer):
    """Ответ человека на вопрос агента (waiting_human -> in_progress)."""
    try:
        q, _store, _db = _v05_queue(self)
        text = str(answer or "").strip()
        if not text:
            return {"ok": False, "error": "пустой ответ"}
        try:
            rid = int(request_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": "request_id должен быть числом"}
        if not q.answer_human(rid, text):
            return {"ok": False, "error": "вопрос уже закрыт или не найден"}
        return {"ok": True, "request_id": rid}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_task_close(self, task_id, ok=True, note=""):
    """Подтвердить/отклонить закрытие задачи (п.5: done наступает ТОЛЬКО решением человека)."""
    try:
        q, _store, _db = _v05_queue(self)
        tid = _v05_task_id(task_id)
        decided = bool(ok)
        if not q.confirm_close(tid, decided_by="user", ok=decided, note=str(note or "")):
            return {"ok": False, "error": "задача не найдена"}
        return {"ok": True, "id": tid, "status": "done" if decided else "in_progress"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_task_ask(self, task_id, question):
    """Задать вопрос человеку из UI (статус задачи -> waiting_human)."""
    try:
        q, _store, _db = _v05_queue(self)
        text = str(question or "").strip()
        if not text:
            return {"ok": False, "error": "пустой вопрос"}
        return {"ok": True, "request_id": q.ask_human(_v05_task_id(task_id), text)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_task_wake(self):
    """Снять агента со сна (п.6): need_work=1 (спать разрешено только при пустой очереди)."""
    try:
        q, _store, _db = _v05_queue(self)
        res = q.wake(need_work=True)
        return {"ok": bool(res.get("ok", True)) if isinstance(res, dict) else True,
                "wake": res}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_task_pause(self, task_id, pause=True):
    """0.9.1 (HR 2deffcc6): ⏸ пауза задачи (status='paused') / ▶ возобновление (-> 'new')."""
    try:
        q, _store, _db = _v05_queue(self)
        ok = q.pause(_v05_task_id(task_id), pause=bool(pause))
        if not ok:
            return {"ok": False, "error": "задача не в паузируемом статусе (wait/new -> пауза; paused -> возобновить)"}
        return {"ok": True, "id": _v05_task_id(task_id),
                "status": "paused" if pause else "new"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# --------------------------------------------------------------------------- #
# 0.6.1 (079a96cf Б.2.4): 14 новых JsApi — тонкие tolerant-обёртки над
# AgentApiMixin (методы добавлены patch_061_api в agent_api.py).
# _js_agent_models не добавляем — он есть с v0.3.0 (контракт не менять,
# "default" добавлен прямо в него). Движок недоступен -> {ok:false,message};
# исключения наружу не летят.
# --------------------------------------------------------------------------- #

def _v061_call(self, name, *args, **kw):
    """Tolerant-делегация: self.svc.agent.<name>(*args, **kw)."""
    agent = getattr(self.svc, "agent", None)
    fn = getattr(agent, name, None) if agent is not None else None
    if not callable(fn):
        return {"ok": False,
                "message": "движок 0.7.0 недоступен (нет метода %s)" % name}
    try:
        return fn(*args, **kw)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": "%s: %s: %s"
                % (name, type(e).__name__, e)}


def _js_agent_settings_get(self):
    """0.6.1: () -> {ok, level, level_opts, limits, prompts_yaml, warnings[]}."""
    return _v061_call(self, "agent_settings_get")


def _js_agent_settings_set(self, level=None, level_opts=None, limits=None,
                           prompts_yaml=None):
    """0.6.1: (level, level_opts, limits, prompts_yaml) -> {ok, level_opts,
    warnings[], config_path} — атомарная запись config.json."""
    return _v061_call(self, "agent_settings_set", level=level,
                      level_opts=level_opts, limits=limits,
                      prompts_yaml=prompts_yaml)


def _js_agent_queue_add(self, title, prompt, level="basic", level_opts=None,
                        priority=5, scheduled_at=None, max_cost_rub=None,
                        max_minutes=None, role=None, logic=None):
    """0.6.1: enqueue в Queue напрямую (планировщик, п.5/п.7)."""
    return _v061_call(self, "agent_queue_add", title=title, prompt=prompt,
                      level=level, level_opts=level_opts, priority=priority,
                      scheduled_at=scheduled_at, max_cost_rub=max_cost_rub,
                      max_minutes=max_minutes, role=role, logic=logic)


def _js_agent_queue_list(self, status=None, limit=100):
    """0.6.1: (status, limit) -> {ok, tasks[], counts{}} (планировщик, G8)."""
    return _v061_call(self, "agent_queue_list", status=status, limit=limit)


def _js_agent_task_detail(self, task_id=None):
    """0.6.1: (task_id) -> {ok, task, usage, questions[], close_request}."""
    return _v061_call(self, "agent_task_detail", task_id=task_id)


def _js_agent_task_history(self, task_id=None, limit=200):
    """0.6.1: (task_id, limit=200) -> {ok, events[]} (п.5)."""
    return _v061_call(self, "agent_task_history", task_id=task_id, limit=limit)


def _js_agent_questions(self):
    """0.6.1: () -> {ok, questions[]} (все ожидающие ответа человека)."""
    return _v061_call(self, "agent_questions")


def _js_agent_question_answer(self, request_id=None, answer=""):
    """0.6.1: (request_id, answer) -> {ok, answered}."""
    return _v061_call(self, "agent_question_answer", request_id=request_id,
                      answer=answer)


def _js_agent_close_confirm(self, task_id=None, approve=True, comment=""):
    """0.6.1: (task_id, approve, comment) -> {ok, status, confirmed}."""
    return _v061_call(self, "agent_close_confirm", task_id=task_id,
                      approve=approve, comment=comment)


def _js_agent_usage(self, task_id=None):
    """0.6.1: (task_id) -> {ok, steps_used, tokens_used, cost_rub, elapsed_sec}."""
    return _v061_call(self, "agent_usage", task_id=task_id)


def _js_agent_sleep_state(self):
    """0.6.1: () -> {ok, sleeping, wake_at, need_work} (п.6)."""
    return _v061_call(self, "agent_sleep_state")


def _js_agent_wake(self):
    """0.6.1: () -> {ok, need_work} — кнопка «Разбудить»."""
    return _v061_call(self, "agent_wake")


def _js_agent_prompts_yaml_list(self):
    """0.6.1: () -> {ok, profiles:[{name,level,role,logic,path}]} (R6)."""
    return _v061_call(self, "agent_prompts_yaml_list")


def _js_agent_prompts_yaml_get(self, name=""):
    """0.6.1: (name) -> {ok, name, yaml} (R6)."""
    return _v061_call(self, "agent_prompts_yaml_get", name=name)


def _js_backlog_list(self, limit=200):
    """0.9.0 s5a: беклог — общий пул задач (агенты+человек), готовых к переводу в доску."""
    try:
        q, _store, _db = _v05_queue(self)
        try:
            n = int(limit) if limit not in (None, "") else 200
        except (TypeError, ValueError):
            n = 200
        return {"ok": True, "items": q.backlog_pool(limit=n)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "items": []}


def _js_backlog_add(self, payload=None):
    """0.9.0 s5a: закинуть задачу в беклог. source='human'|'agent:<имя>'."""
    try:
        q, _store, _db = _v05_queue(self)
        p = payload if isinstance(payload, dict) else {}
        title = str(p.get("title") or "").strip()
        prompt = str(p.get("prompt") or "").strip()
        if not title or not prompt:
            return {"ok": False, "error": "нужны название и текст задачи"}
        level = _TASK_LEVEL_ALIAS.get(str(p.get("level") or "basic").strip().lower())
        if level is None:
            return {"ok": False, "error": "уровень должен быть одним из %s" % (list(TASK_LEVELS),)}
        raw_prio = p.get("priority")
        try:
            priority = 5 if raw_prio in (None, "") else int(raw_prio)
        except (TypeError, ValueError):
            return {"ok": False, "error": "приоритет должен быть целым числом"}
        source = str(p.get("source") or "human").strip()[:64] or "human"
        opts = p.get("level_opts") if isinstance(p.get("level_opts"), dict) else {}
        tid = q.backlog_add(title, prompt, source=source, level=level,
                           priority=priority, level_opts=opts)
        return {"ok": True, "id": tid, "level": level, "priority": priority}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_backlog_to_board(self, task_id):
    """0.9.0 s5a: перевести задачу из беклога в доску (status backlog -> new)."""
    try:
        q, _store, _db = _v05_queue(self)
        tid = _v05_task_id(task_id)
        if not q.backlog_to_board(tid):
            return {"ok": False, "error": "задача не найдена в беклоге"}
        return {"ok": True, "id": tid, "status": "new"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_archive_list(self, limit=200, period=None):
    """0.9.0 s5a: архив — выполненные/отменённые задачи + зависшие HR>24ч (история по периодам)."""
    try:
        q, _store, _db = _v05_queue(self)
        try:
            n = int(limit) if limit not in (None, "") else 200
        except (TypeError, ValueError):
            n = 200
        per = str(period).strip() if period else None
        return {"ok": True, "items": q.archive_list(limit=n, period=per)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "items": []}


def _v061_board(q, limit=200):
    """0.6.1 (079a96cf R6): доска с расходом (v_task_usage_board -> board_v3);
    v3-схема -> обычный board()."""
    try:
        if hasattr(q, "board_v3"):
            return q.board_v3(limit) or []
    except Exception:  # noqa: BLE001
        pass
    try:
        return q.board() or []
    except Exception:  # noqa: BLE001
        return []

# 0.9.3 (47aa6c4c, A7): MCP — перезапуск/вкл-выкл сервера (экран расширений)



# --------------------------------------------------------------------------- #
# 0.9.4 ФИКС-A (P0, HR 1ffb7aa0): _mcp_* / agent_skills_* — методы
# AgentApiMixin (agent_api.py), который подключается к движку, но НЕ к
# AgentService. Вызов self.svc.agent._mcp_servers_view() ронял agent_settings
# (AttributeError, у человека 27.12 x8) и молча убивал экран настроек.
# Здесь — прямые вызовы пакета hive_agent без AgentService. Тихая неудача -> [].
# --------------------------------------------------------------------------- #
def _kg094_self_cfg(self):
    svc = getattr(self, "svc", None)
    cfg = getattr(svc, "cfg", None) if svc is not None else None
    return cfg if isinstance(cfg, dict) else {}


def _kg094_mcp_servers_view(self):
    """MCP-серверы для экрана расширений (модуль моста, без AgentService)."""
    try:
        from hive_agent.mcp import bridge as _b
        return _b.servers_view()
    except Exception:  # noqa: BLE001
        return []


def _kg094_mcp_call(self, method, name, *args, **kw):
    """restart/set_enabled через модуль моста; ошибка -> {ok:False, error}."""
    try:
        from hive_agent.mcp import bridge as _b
        fn = getattr(_b, method, None)
        if not callable(fn):
            return {"ok": False, "error": "hive_agent.mcp.bridge.%s недоступен" % method}
        return fn(str(name or ""), *args, **kw)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _kg094_skills_list(self):
    """Список навыков (0.9.3 skills) без AgentService."""
    try:
        from hive_agent import skills as _sk
        import inspect
        fn = getattr(_sk, "list_skills", None)
        if not callable(fn):
            return {"ok": True, "skills": [], "note": "skills.list_skills нет"}
        try:
            if inspect.signature(fn).parameters:
                res = fn(_kg094_self_cfg(self))
            else:
                res = fn()
        except TypeError:
            res = fn()
        if isinstance(res, dict):
            return res
        return {"ok": True, "skills": res}
    except Exception as e:  # noqa: BLE001
        return {"ok": True, "skills": [], "error": "%s: %s" % (type(e).__name__, e)}


def _kg094_skill_set(self, name=""):
    """Активация навыка без AgentService; персист agent.skill в config.json."""
    nm = str(name or "").strip()
    res = None
    try:
        from hive_agent import skills as _sk
        import inspect
        fn = getattr(_sk, "set_skill", None)
        if callable(fn):
            try:
                if inspect.signature(fn).parameters:
                    res = fn(_kg094_self_cfg(self), nm)
                else:
                    res = fn(nm)
            except TypeError:
                res = fn(nm)
    except Exception:  # noqa: BLE001
        pass
    # персист agent.skill в config.json (семантика 0.9.3 AgentApiMixin)
    try:
        cfg = _kg094_self_cfg(self)
        if isinstance(cfg, dict):
            agent = cfg.setdefault("agent", {})
            if nm:
                agent["skill"] = nm
            else:
                agent.pop("skill", None)
            from api_core import save_config
            save_config(cfg)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(res, dict):
        return res
    return {"ok": True, "skill": nm or ""}


def _js_mcp_restart(self, name):
    """0.9.3 (47aa6c4c, A7): «Перезапустить» MCP-сервер (сброс счётчика попыток)."""
    # 0.9.4 ФИКС-A: напрямую через модуль моста (без AgentService)
    return _kg094_mcp_call(self, "restart", name)


def _js_mcp_set_enabled(self, name, enabled=True):
    """0.9.3 (47aa6c4c, A7): вкл/выкл MCP-сервер (enabled в config.json + reload)."""
    # 0.9.4 ФИКС-A: напрямую через модуль моста + персист enabled в config.json
    res = _kg094_mcp_call(self, "set_enabled", name, bool(enabled))
    try:
        if isinstance(res, dict) and res.get("ok"):
            cfg = _kg094_self_cfg(self)
            if isinstance(cfg, dict):
                sec = cfg.setdefault("mcp", {}).setdefault("servers", [])
                for s in sec:
                    if isinstance(s, dict) and s.get("name") == str(name or ""):
                        s["enabled"] = bool(enabled)
                from api_core import save_config
                save_config(cfg)
    except Exception:  # noqa: BLE001
        pass
    return res


_JS_METHODS = {
    "agent_start": _js_agent_start,
    "agent_models": _js_agent_models,
    "agent_tools": _js_agent_tools,
    "agent_poll": _js_agent_poll,
    "agent_stop": _js_agent_stop,
    "agent_tasks": _js_agent_tasks,     # M2 (0.6.0): снимок диспетчера (M5)
    "agent_status": _js_agent_status,
    "tool_confirm": _js_tool_confirm,
    "human_answer": _js_human_answer,   # v0.3.7 (4820cd03, Пакет A)
    "agent_policy_get": _js_agent_policy_get,
    "agent_policy_set": _js_agent_policy_set,
    "agent_new_session": _js_agent_new_session,
    "agent_settings": _js_agent_settings,
    # v0.3.5 (HR 9ef74cfc): явное сохранение настроек вкладки «Агент»
    "agent_settings_save": _js_agent_settings_save,
    "agent_pick_workdirs": _js_agent_pick_workdirs,
    # v0.3.3 (81679b76): панель «Интеграции и переменные среды»
    "integ_get": _js_integ_get,
    "integ_save": _js_integ_save,
    "integ_test": _js_integ_test,
    "integ_open_portal": _js_integ_open_portal,
    "save_text_file": _js_save_text_file,
    # v0.5.0 (199251a8): UI-мост — экран «Настройки» (kg_settings) + конвейер инструментов
    "settings_view": _js_settings_view,
    "settings_apply": _js_settings_apply,
    "settings_save": _js_settings_save,
    "settings_repair": _js_settings_repair,
    "db_init": _js_db_init,
    "tools_pending": _js_tools_pending,
    "tools_approve": _js_tools_approve,
    "tools_reject": _js_tools_reject,
    "tools_revoke": _js_tools_revoke,
    # v0.5.2 (1f2e9eab): экран «Задачи» — очередь/уровни/история/вопрос-ответ/закрытие
    # 0.6.1 (079a96cf Б.2.4): 14 новых JsApi (agent_models — с v0.3.0)
    "agent_settings_get": _js_agent_settings_get,
    "agent_settings_set": _js_agent_settings_set,
    "agent_queue_add": _js_agent_queue_add,
    "agent_queue_list": _js_agent_queue_list,
    "agent_task_detail": _js_agent_task_detail,
    "agent_task_history": _js_agent_task_history,
    "agent_questions": _js_agent_questions,
    "agent_question_answer": _js_agent_question_answer,
    "agent_close_confirm": _js_agent_close_confirm,
    "agent_usage": _js_agent_usage,
    "agent_sleep_state": _js_agent_sleep_state,
    "agent_wake": _js_agent_wake,
    "agent_prompts_yaml_list": _js_agent_prompts_yaml_list,
    "agent_prompts_yaml_get": _js_agent_prompts_yaml_get,
    "task_view": _js_task_view,
    "engine_start": _js_engine_start,
    "task_create": _js_task_create,
    "task_history": _js_task_history,
    "task_answer": _js_task_answer,
    "task_close": _js_task_close,
    "task_ask": _js_task_ask,
    "task_wake": _js_task_wake,
    "task_pause": _js_task_pause,  # 0.9.1 (HR 2deffcc6): пауза/возобновление
    # 0.9.0 s5a (key_alfa): беклог задач + архив задач (GO человека 27.12, HR 71aa00f8)
    "backlog_list": _js_backlog_list,
    "backlog_add": _js_backlog_add,
    "backlog_to_board": _js_backlog_to_board,
    "archive_list": _js_archive_list,
    # 0.9.3 (47aa6c4c, A7): MCP — перезапуск/вкл-выкл сервера из UI
    "mcp_restart": _js_mcp_restart,
    "mcp_set_enabled": _js_mcp_set_enabled,
    # 0.9.3 (47aa6c4c, вариант B): НАВЫКИ — список/выбор/сброс
    "agent_skills_list": _kg094_skills_list,   # 0.9.4 ФИКС-A
    "agent_skill_set": _kg094_skill_set,   # 0.9.4 ФИКС-A
}


# --------------------------------------------------------------------------- #
# tkinter-fallback: окно «Агент» (ui_spec §7)
# --------------------------------------------------------------------------- #

def open_agent_window(root, service):
    """Toplevel-окно агента для tkinter-fallback."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    agent = service.agent
    win = tk.Toplevel(root)
    win.title("Агент — hive")
    win.geometry("980x700")
    win.configure(bg="#1e1e1e")

    st = {"workdirs": [], "running": False}

    top = ttk.Frame(win, padding=6)
    top.pack(fill="x")
    ttk.Label(top, text="Модель:").grid(row=0, column=0, sticky="w")
    agent_cfg = service.cfg.get("agent") or {}
    model_var = tk.StringVar(value=agent_cfg.get("model")
                             or service.cfg.get("chat_model", ""))
    ttk.Entry(top, textvariable=model_var, width=28).grid(row=0, column=1, sticky="w")
    ttk.Label(top, text="max_steps:").grid(row=0, column=2, sticky="w", padx=(8, 0))
    steps_var = tk.IntVar(value=int(agent_cfg.get("max_steps", 20)))
    ttk.Spinbox(top, from_=1, to=60, textvariable=steps_var, width=5).grid(row=0, column=3)
    ttk.Label(top, text="max_tokens:").grid(row=0, column=4, sticky="w", padx=(8, 0))
    toks_var = tk.IntVar(value=int(agent_cfg.get("max_tokens", 4096)))
    ttk.Spinbox(top, from_=256, to=32768, increment=256,
                textvariable=toks_var, width=7).grid(row=0, column=5)

    wd = ttk.Frame(win, padding=(6, 0))
    wd.pack(fill="x")
    ttk.Label(wd, text="Каталоги (workdirs):").pack(side="left")
    wd_list = tk.Listbox(wd, height=3, bg="#252526", fg="#e0e0e0")
    wd_list.pack(side="left", fill="x", expand=True, padx=4)

    def add_wd():
        p = filedialog.askdirectory(title="Добавить каталог")
        if p:
            rp = os.path.realpath(p)
            if rp not in st["workdirs"]:
                st["workdirs"].append(rp)
                wd_list.insert("end", rp)

    def del_wd():
        sel = wd_list.curselection()
        if sel:
            st["workdirs"].pop(sel[0])
            wd_list.delete(sel[0])

    ttk.Button(wd, text="+ Добавить", command=add_wd).pack(side="left")
    ttk.Button(wd, text="×", width=3, command=del_wd).pack(side="left", padx=2)

    task_frame = ttk.Frame(win, padding=6)
    task_frame.pack(fill="x")
    ttk.Label(task_frame, text="Задача:").pack(anchor="w")
    task_txt = tk.Text(task_frame, height=4, bg="#1e1e1e", fg="#e0e0e0",
                       insertbackground="#fff", wrap="word")
    task_txt.pack(fill="x")

    btns = ttk.Frame(win, padding=(6, 0))
    btns.pack(fill="x")
    btn_start = ttk.Button(btns, text="Запустить агента")
    btn_start.pack(side="left")
    btn_stop = ttk.Button(btns, text="Stop", state="disabled")
    btn_stop.pack(side="left", padx=4)
    ttk.Button(btns, text="Новая сессия",
               command=lambda: agent.new_session()).pack(side="left", padx=4)

    log = tk.Text(win, bg="#1a1a1a", fg="#d4d4d4", wrap="word")
    log.pack(fill="both", expand=True, padx=6, pady=4)
    for tag, color in (("user", "#4fc3f7"), ("assistant", "#e0e0e0"),
                       ("reasoning", "#8a8a8a"), ("tool_ok", "#4ec9b0"),
                       ("tool_err", "#f48771"), ("thinking", "#8a8a8a")):
        log.tag_configure(tag, foreground=color)
    log.tag_configure("error", foreground="#f48771", background="#5a1d1d")

    status_var = tk.StringVar(value="idle")
    ttk.Label(win, textvariable=status_var, anchor="w").pack(fill="x", padx=6, pady=2)

    def append(text, tag=None):
        log.insert("end", text, tag or ())
        log.see("end")

    def render(ev):
        t = ev.get("type")
        if t == "thinking":
            append("[thinking] %s\n" % ev.get("text", ""), "thinking")
        elif t == "reasoning":
            append("[reasoning] %s\n" % (ev.get("text") or ev.get("content") or ""),
                   "reasoning")
        elif t == "tool_call_start":
            append("🔧 %s %s\n" % (ev.get("name"), json.dumps(
                ev.get("args") or {}, ensure_ascii=False)[:200]), "tool_ok")
        elif t == "tool_confirm_required":
            allow = messagebox.askyesno(
                "Подтвердить запуск скрипта?",
                "Инструмент %s\n\n%s\n\nРазрешить выполнение?"
                % (ev.get("name"), json.dumps(ev.get("args") or {},
                                              ensure_ascii=False)[:800]))
            agent.confirm(ev.get("tool_call_id"), allow)
            append("[confirm] %s -> %s\n" % (ev.get("name"),
                                             "разрешено" if allow else "отклонено"),
                   "tool_ok" if allow else "tool_err")
        elif t == "tool_call_result":
            ok = ev.get("ok")
            append("   -> %s (%sмс) %s\n" % ("ok" if ok else "ОШИБКА",
                                             ev.get("latency_ms"),
                                             str(ev.get("result"))[:300]),
                   "tool_ok" if ok else "tool_err")
        elif t == "assistant_message":
            append("\nАгент: %s\n" % (ev.get("text") or ev.get("content") or ""),
                   "assistant")
        elif t == "usage":
            status_var.set("tok/s %s | prompt %s / compl %s / total %s | шаг %s"
                           % (ev.get("tok_s"), ev.get("prompt"), ev.get("completion"),
                              ev.get("total"), ev.get("steps")))
        elif t == "done":
            append("\n[done] %s\n" % (ev.get("text") or ""), "assistant")
        elif t == "stopped":
            append("\n[stopped]\n", "tool_err")
        elif t == "error":
            append("\n[error] %s\n" % ev.get("message"), "error")

    def poll():
        p = agent.poll()
        for ev in p["events"]:
            render(ev)
        if p["running"]:
            status_var.set("%s | %s | %.0fs" % (p["status"],
                                                p["usage"].get("tok_s", "-"),
                                                p["elapsed"]))
            win.after(250, poll)
        else:
            st["running"] = False
            btn_start.config(state="normal")
            btn_stop.config(state="disabled")
            status_var.set("idle | %s" % (p.get("error") or "готово"))

    def do_start():
        task = task_txt.get("1.0", "end").strip()
        r = agent.start(model_var.get().strip(), st["workdirs"], task,
                        {"max_steps": steps_var.get(), "max_tokens": toks_var.get()})
        if not r.get("ok"):
            messagebox.showwarning("Агент", r.get("message", "не удалось запустить"))
            return
        append("\nВы: %s\n" % task, "user")
        st["running"] = True
        btn_start.config(state="disabled")
        btn_stop.config(state="normal")
        poll()

    btn_start.config(command=do_start)
    btn_stop.config(command=lambda: agent.stop())
    win.protocol("WM_DELETE_WINDOW", lambda: (agent.stop(), win.destroy()))


def _add_agent_menu(root, service):
    """Пункт меню «Агент…» в tkinter-окне (не ломая pack-раскладку)."""
    import tkinter as tk
    try:
        menubar = tk.Menu(root)
        menubar.add_command(label="Агент…",
                            command=lambda: open_agent_window(root, service))
        root.config(menu=menubar)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# install / install_hook
# --------------------------------------------------------------------------- #


def _client_module():
    """Найти модуль клиента в любом режиме запуска.

    P0-фикс (f89fbdcb): в PyInstaller-exe главный скрипт исполняется как
    '__main__', поэтому sys.modules['hive_client'] ОТСУТСТВУЕТ и исходный
    resolver молча возвращал None -> методы agent_* не навешивались на JsApi
    (мёртвая кнопка «+ Добавить каталог», пустое поле модели, нет вкладки).
    """
    import sys
    mod = sys.modules.get("hive_client")
    if mod is not None:
        return mod
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "JsApi"):
        return main
    return None


def install(service, client_module=None):
    """Подключить агента: service.agent + JsApi.agent_* + tk-меню «Агент…»."""
    if getattr(service, "agent", None) is None:
        service.agent = AgentService(service)

    mod = client_module
    if mod is None:
        mod = _client_module()
    if mod is not None:
        jsapi = getattr(mod, "JsApi", None)
        if jsapi is not None:
            for name, fn in _JS_METHODS.items():
                if not hasattr(jsapi, name):
                    setattr(jsapi, name, fn)
        try:
            import tkinter as tk
            if not getattr(tk.Tk, "_hive_agent_patched", False):
                orig = tk.Tk.mainloop

                def _mainloop(self, n=0):
                    try:
                        _add_agent_menu(self, service)
                    except Exception:  # noqa: BLE001
                        pass
                    return orig(self, n)

                tk.Tk.mainloop = _mainloop
                tk.Tk._hive_agent_patched = True
        except Exception:  # noqa: BLE001
            pass
    return service.agent


def _patch_client_module():
    """Пропатчить JsApi/run_tk/run_pywebview в уже импортированном клиенте."""
    mod = _client_module()
    if mod is None or getattr(mod, "_s4_agent_patched", False):
        return False

    jsapi = getattr(mod, "JsApi", None)
    if jsapi is not None:
        for name, fn in _JS_METHODS.items():
            if not hasattr(jsapi, name):
                setattr(jsapi, name, fn)
        orig_init = jsapi.__init__

        def _init(self, service):
            orig_init(self, service)
            try:
                install(service, mod)
            except Exception:  # noqa: BLE001
                pass

        jsapi.__init__ = _init

    def _wrap(fn):
        def wrapper(service, *a, **kw):
            try:
                install(service, mod)
            except Exception:  # noqa: BLE001
                pass
            return fn(service, *a, **kw)
        wrapper._s4_wrapped = True
        return wrapper

    for fname in ("run_tk", "run_pywebview"):
        fn = getattr(mod, fname, None)
        if fn is not None and not getattr(fn, "_s4_wrapped", False):
            setattr(mod, fname, _wrap(fn))

    mod._s4_agent_patched = True
    return True


def install_hook():
    """Обернуть api_core.load_config: патч клиента выполняется ПОЗЖЕ импорта.

    Почему так: hive_client.py — 1008 строк, а в контуре df-агентов нет
    инструмента in-place правки (только file_write целиком), поэтому перезапись
    «по памяти» рискованна. Первый вызов load_config происходит в
    Service.__init__ — уже после полного импорта hive_client, когда
    JsApi/run_tk/run_pywebview определены. Хук идемпотентен.
    """
    try:
        import api_core
    except Exception:  # noqa: BLE001
        return False
    orig = getattr(api_core, "load_config", None)
    if orig is None or getattr(orig, "_s4_wrapped", False):
        return False

    def wrapped(*a, **kw):
        try:
            import agent_tab as _m          # динамически: учитывает reload
            _m._patch_client_module()
        except Exception:  # noqa: BLE001
            pass
        return orig(*a, **kw)

    wrapped._s4_wrapped = True
    api_core.load_config = wrapped
    return True


def _kg156_norm(raw):
    # v0.5.3 (HTQ fc3aa491): единая нормализация моделей -> list[str] (см. api_core).
    try:
        import api_core as _ac
        _f=getattr(_ac,"normalize_models",None)
        if callable(_f): return _f(raw)
    except Exception:
        pass
    names=[]
    for m in raw or []:
        if isinstance(m,dict):
            n=m.get("id") or m.get("name") or m.get("model") or ""
        else:
            n=m or ""
        n=str(n).strip()
        if n and n not in names: names.append(n)
    return names


def _kg156_models_obj(raw):
    # 0.8.2 (r218): нормализация в list[{id, vision}] ДЛЯ UI-выпадающего списка.
    # (_kg156_norm даёт list[str] - контракт настроек; JS renderModelSelect ждёт объекты.)
    out = []
    for m in raw or []:
        if isinstance(m, dict):
            mid = str(m.get("id") or m.get("name") or m.get("model") or "").strip()
            vis = bool(m.get("vision"))
        else:
            mid = str(m or "").strip()
            vis = False
        if mid and mid not in [x["id"] for x in out]:
            out.append({"id": mid, "vision": vis})
    return out


# --------------------------------------------------------------------------- #
# key_alfa ФИКС 0.9.4+ (P0; жалоба человека 27.12 «не сохраняются выбранные модели»;
# GO человека «полный фикс» — HR 02359db2).
#
# Корень: 14 tolerant-обёрток _v061_call делегируют в self.svc.agent.<name>, но эти
# методы живут в AgentApiMixin (agent_api.py) и НЕ приклеены к AgentService, а сам
# agent_api.py никто не импортирует -> в frozen exe его нет ВООБЩЕ (TOC exe 0.9.0..0.9.4:
# agent_api = 0 вхождений, agent_tab = 1, api_core = 1).
# Следствие в exe: agent_settings_get -> {'ok': False, 'message': 'движок 0.7.0
# недоступен (нет метода agent_settings_get)'} -> loadModeBlock() не получает
# level_opts -> селекты моделей ПУСТЫЕ, «Сохранить режим» -> «не сохранено».
# И отдельно: _js_agent_tasks зовёт agent.tasks(), а метод называется agent_tasks.
#
# Идемпотентно; если agent_api отсутствует — поведение как раньше.
# --------------------------------------------------------------------------- #
def _attach_agent_api_mixin():
    try:
        import agent_api as _api_mod
    except Exception:  # noqa: BLE001
        return False
    mix = getattr(_api_mod, "AgentApiMixin", None)
    if mix is None:
        return False
    added = 0
    for _n, _fn in vars(mix).items():
        if _n.startswith("__") or not callable(_fn):
            continue
        if not hasattr(AgentService, _n):
            setattr(AgentService, _n, _fn)
            added += 1
    # _js_agent_tasks зовёт agent.tasks(), метод называется agent_tasks
    if hasattr(AgentService, "agent_tasks") and not hasattr(AgentService, "tasks"):
        AgentService.tasks = AgentService.agent_tasks
    return added > 0


def _ka_init_mixin_state():
    """Ленивая инициализация полей AgentApiMixin на экземпляре AgentService.
    _init_agent_state() в agent_api.py писался под JsApi.__init__ и сам никем не
    вызывается — без него agent_tasks падает на self._agent_dispatcher."""
    _orig_init = AgentService.__init__

    def _ka_init(self, *a, **k):
        _orig_init(self, *a, **k)
        try:
            # ka_g29_state (key_alfa rest#21): sentinel по _agent_events, а НЕ по
            # _agent_dispatcher — его выставляет alias автозапуска ещё внутри
            # __init__ (иначе _init_agent_state не зовётся и agent_poll падает:
            # AttributeError 'AgentService' object has no attribute '_agent_events').
            if not hasattr(self, "_agent_events"):
                fn = getattr(AgentService, "_init_agent_state", None)
                if callable(fn):
                    fn(self)
                # _init_agent_state ставит _agent_dispatcher = None — вернуть
                # диспетчер автозапуска, иначе agent_poll снова его не увидит.
                _d = getattr(self, "_dispatcher", None)
                if _d is not None and getattr(self, "_agent_dispatcher", None) is None:
                    self._agent_dispatcher = _d
        except Exception:  # noqa: BLE001
            pass

    AgentService.__init__ = _ka_init


try:
    if _attach_agent_api_mixin():
        _ka_init_mixin_state()
except Exception:  # noqa: BLE001
    pass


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

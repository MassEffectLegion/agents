# -*- coding: utf-8 -*-
"""agent_api_m1.py — методы JsApi для вкладки «Агент» (S4, f4469eda) + стадия M1.

M1 движка hive 0.6.0 (задача 4077ddd8, HTQ d3c86fc9): «очередь как единственный
вход + lease/reaper, БЕЗ параллелизма». Файл — полный файл-результат по образцу
исходника `agent_api.py` (367 стр.); изменения ТОЛЬКО аддитивные:

  * `agent_start(model, workdirs, task, config, task_id=None)` — новый параметр
    `task_id` (плюс приём `task_id` из `config["task_id"]` — обратная совместимость
    с 0.5.x, где UI клал id задачи в config);
  * `task_id` передан  -> задача берётся из очереди (`v05_dev/kg_queue.py`):
    `Queue(db).claim_task(task_id, worker_id, lease_sec)` либо `claim_next(...)`
    при `task_id == "auto"`; `config["task_id"] = str(id)`; дальше прежний путь
    (AgentLoop / поток / бюджет S4 как в 0.5.x);
  * `task_id` НЕ передан -> поведение 0.5.x ПОБАЙТОВО: очередь не вызывается,
    ничего не энкейдим/не клаимим, `budget=None`, потоков по-прежнему 1,
    guard «агент уже работает» НЕ снят (параллелизм — стадия M2);
  * возврат: `{ok, session_id, task_id}` (старое поле `session_id` сохранено);
  * ошибки очереди (нет задачи / уже занята / lease / нет kg_queue) ->
    `{ok: False, message: ...}` без падения UI и без исключений наружу.

Сигнатуры `agent_poll` / `agent_stop` / `tool_confirm` НЕ менялись (это M2/M5).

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


class AgentApiMixin:
    """Mixin для JsApi: методы агента (agent_start, agent_poll, agent_stop и т.д.)."""

    def _init_agent_state(self):
        """Инициализация состояния агента (вызывается из JsApi.__init__)."""
        self._agent_worker = None
        self._agent_events = queue.Queue()
        self._agent_stop = threading.Event()
        self._agent_store = None
        self._agent_session_id = None
        self._agent_confirm_queue = queue.Queue()   # (наследие; более не используется)
        # v0.3.4 (99446aca): реестр ожидающих подтверждений tool_call_id -> {event, allow,
        # name, decision}. Старая реализация клала ЗАПРОС в ту же очередь, что и ОТВЕТ, и
        # делала get() без таймаута: поток забирал собственный запрос (без ключа allow) и
        # возвращал False, а ответ пользователя оставался в очереди и читался как ответ
        # для СЛЕДУЮЩЕГО инструмента. Плюс кнопка в UI «протухала» — ответ становился
        # бессмысленным. Теперь: сопоставление по tool_call_id + идемпотентный ответ + TTL.
        self._agent_pending = {}
        self._agent_pending_lock = threading.Lock()
        self._agent_running = False
        self._agent_error = None
        # M1 (0.6.0): задача очереди, бюджет S4 и объект очереди (для finish при сбое)
        self._agent_task_id = None
        self._agent_budget = None
        self._agent_queue = None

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
        """Queue(db) из v05_dev/kg_queue.py (M1). Бросает ImportError, если слоя нет."""
        _v05 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v05_dev")
        if os.path.isdir(_v05) and _v05 not in sys.path:
            sys.path.insert(0, _v05)
        import kg_queue
        db_path = (config or {}).get("queue_db") or os.path.join(
            str(Path(__file__).parent), "hive.db")
        return kg_queue.Queue(db_path)

    def agent_start(self, model, workdirs, task, config, task_id=None):
        """Запуск агента: создать AgentLoop + поток. Возвращает {ok, session_id, task_id}.

        M1 (0.6.0): если передан task_id (аргументом или в config["task_id"]) —
        очередь становится единственным входом: claim_task/claim_next + lease,
        config["task_id"]=str(id), бюджет S4 как в 0.5.x. Если task_id НЕ передан —
        поведение 0.5.x побайтово: очередь не вызывается, budget=None, потоков 1,
        guard «агент уже работает» сохранён (параллелизм — стадия M2).
        """
        if not HAVE_AGENT:
            return {"ok": False, "message": "пакет hive_agent не найден: " + AGENT_IMPORT_ERROR}
        if self._agent_running:
            return {"ok": False, "message": "агент уже работает, нажмите Stop"}
        if not workdirs:
            return {"ok": False, "message": "добавьте хотя бы один каталог"}

        # --- M1: вход через очередь (только если task_id передан) -----------
        config = dict(config or {})
        queue_obj = None
        queue_row = None
        if _has_task_id(config, task_id):
            try:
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

            # Store (sqlite)
            db_path = os.path.join(str(Path(__file__).parent), "hive.db")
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
            def confirm_cb(tool_call_id, name, args):
                """Блокирующий колбэк из агент-потока: ждём ответ по СВОЕМУ tool_call_id.

                v0.3.4 (99446aca): повторный вызов с тем же id переиспользует запись
                (не затирает), ожидание ограничено timeout, по истечении — отказ и
                событие tool_confirm_expired (агент продолжает, а не висит).
                """
                try:
                    timeout = max(0, int(((getattr(self, "svc", None) and (self.svc.cfg or {})) or {}).get("agent", {})
                                         .get("confirm_timeout_sec", 120)))
                except (TypeError, ValueError, AttributeError):
                    timeout = 120
                with self._agent_pending_lock:
                    rec = self._agent_pending.get(tool_call_id)
                    fresh = rec is None
                    if fresh:
                        rec = {"event": threading.Event(), "allow": False,
                               "decision": None, "name": name, "args": args,
                               "deadline": (time.time() + timeout) if timeout > 0 else None}
                        self._agent_pending[tool_call_id] = rec
                if fresh:
                    self._agent_events.put({"type": "tool_confirm_timer",
                                            "tool_call_id": tool_call_id,
                                            "timeout_sec": timeout})
                while True:
                    if rec["event"].wait(0.25):
                        break
                    if self._agent_stop.is_set():
                        break
                    if rec["deadline"] is not None and time.time() > rec["deadline"]:
                        with self._agent_pending_lock:
                            self._agent_pending.pop(tool_call_id, None)
                        self._agent_events.put({"type": "tool_confirm_expired",
                                                "tool_call_id": tool_call_id, "name": name,
                                                "timeout_sec": timeout})
                        return False
                with self._agent_pending_lock:
                    self._agent_pending.pop(tool_call_id, None)
                return bool(rec["allow"])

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
            return {"ok": True, "session_id": self._agent_session_id,
                    "task_id": self._agent_task_id}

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

    def agent_poll(self):
        """Дренаж очереди событий агента (паттерн chat_poll)."""
        events = []
        while not self._agent_events.empty():
            try:
                events.append(self._agent_events.get_nowait())
            except queue.Empty:
                break

        status = "idle"
        if self._agent_running:
            status = "running"
        elif self._agent_error:
            status = "error"

        usage = {}
        if self._agent_store and self._agent_session_id:
            try:
                usage = self._agent_store.session_usage(self._agent_session_id)
            except Exception:
                pass

        return {
            "events": events,
            "running": self._agent_running,
            "status": status,
            "usage": usage,
            "error": self._agent_error
        }

    def agent_stop(self):
        """Остановить агента."""
        self._agent_stop.set()
        return {"ok": True}

    def agent_new_session(self):
        """Новая сессия агента (очистить UI, создать новый session_id)."""
        # Для MVP: просто сбросить состояние
        self._agent_session_id = None
        self._agent_error = None
        return {"ok": True}

    def tool_confirm(self, tool_call_id, allow, decision=None):
        """Ответ на подтверждение инструмента (v0.3.4: decision once|session|always).

        Идемпотентно: если подтверждения уже нет (истёк срок / нажали второй раз) —
        возвращаем ok+already вместо ошибки, чтобы UI не «ломал» кнопку.
        """
        decision = decision if decision in ("once", "session", "always") else "once"
        with self._agent_pending_lock:
            rec = self._agent_pending.get(tool_call_id)
        if not rec:
            return {"ok": True, "already": True,
                    "message": "подтверждение уже обработано или срок ожидания истёк"}
        if rec.get("decision") is not None:
            return {"ok": True, "already": True}
        rec["allow"] = bool(allow)
        rec["decision"] = decision
        rec["event"].set()
        return {"ok": True, "decision": decision, "tool_call_id": tool_call_id}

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

            db_path = os.path.join(str(Path(__file__).parent), "hive.db")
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
            db_path = os.path.join(str(Path(__file__).parent), "hive.db")
            store = Store(db_path)
            count = store.rag_count()
            return {"ok": True, "chunks": count}
        except Exception as e:
            return {"ok": False, "message": str(e)}

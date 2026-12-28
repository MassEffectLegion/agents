# -*- coding: utf-8 -*-
"""test_ui_m2.py — M2 (0.6.0) UI-мост: диспетчер как единственный вход + backward-compat.

Stdlib-only: без сети, без tkinter, без sqlite, без реального LLM.
`AgentConfig/Store/AgentLoop/s4_budget` подменяются фейками, диспетчер —
FakeDispatcher (считает submit/cancel/poll), очередь — FakeQueue (как в M1).

Покрывает ТЗ SUBTASK 2 (4077ddd8_m2_coord.md §Б.2) и сценарии спеки §В.1 M2:
  (h) чистые хелперы: _m2_level_of / _m2_max_parallel / _m2_queue_enabled /
      _m2_pending_key / _m2_pick_pending_key;
  (a) agent_start БЕЗ task_id -> dispatcher.submit -> {ok, task_id, queued=True,
      session_id=None, max_parallel, level}; guard «агент уже работает» СНЯТ;
  (b) 3 запуска подряд (level=high) -> 3 submit в ОДИН диспетчер-синглтон,
      max_parallel=3; basic -> max_parallel=1 (регресс S7);
  (c) ветка «без очереди» (config["engine"]["queue"] is False): guard НА МЕСТЕ,
      диспетчер НЕ поднимается, путь 0.5.x побайтово (queued=False);
  (d) M1-регресс: task_id -> claim_task/claim_next, task_id в ответе,
      queued=False, сбой после claim -> finish(failed);
  (e) agent_poll: СТАРЫЕ ключи (events/running/status/usage/error) + новые
      (tasks/max_parallel/n_active/since_id); каждое событие диспетчера с
      task_id; без диспетчера — прежний дренаж self._agent_events;
  (f) agent_stop(None) -> снять ВСЕ активные (snapshot.active -> cancel);
      agent_stop(task_id) -> ровно одну; без диспетчера -> ok=False;
  (g) agent_tasks() -> snapshot() / внятное сообщение, когда диспетчера нет;
  (i) толерантность: диспетчер недоступен / submit бросает -> ok=False,
      исключения наружу НЕ летят (UI не падает);
  (j) гонка confirm (§Б.1.2 п.3): ключ (task_id, tool_call_id) — task_id
      задан -> точное попадание; task_id=None -> единственный pending;
      повторный ответ -> already=True.

Запуск:  python test_ui_m2.py        (exit 0 = все проверки прошли)
"""
from __future__ import annotations

import importlib.util
import os
import queue
import sys
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MOD_PATH = os.path.join(HERE, "agent_api_m2.py")

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("PASS  %s" % name)
    else:
        FAIL.append((name, detail))
        print("FAIL  %s  %s" % (name, detail))


def load_module():
    spec = importlib.util.spec_from_file_location("agent_api_m2", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_api_m2"] = mod
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# Фейки
# --------------------------------------------------------------------------- #
class FakeDispatcher:
    """Диспетчер-двойник (контракт §Б.1.1–Б.1.3): только то, что зовёт UI."""

    def __init__(self, max_parallel=1, submit_exc=None, cancel_map=None,
                 poll_ret=None, snap_ret=None):
        self.max_parallel = max_parallel
        self.submits = []
        self.cancels = []
        self.polls = []
        self.snapshots = 0
        self.started = 0
        self.stopped = 0
        self._next_id = 100
        self.submit_exc = submit_exc
        self.cancel_map = cancel_map if cancel_map is not None else {}
        self.poll_ret = poll_ret or {}
        self.snap_ret = snap_ret or {"running": True, "n_active": 0, "active": []}

    def start(self):
        self.started += 1

    def stop(self, grace_sec=5.0):
        self.stopped += 1

    def submit(self, **kw):
        self.submits.append(kw)
        if self.submit_exc:
            raise self.submit_exc
        self._next_id += 1
        return self._next_id

    def cancel(self, task_id):
        self.cancels.append(task_id)
        return bool(self.cancel_map.get(task_id, True))

    def running_count(self):
        return int(self.snap_ret.get("n_active") or 0)

    def snapshot(self):
        self.snapshots += 1
        return self.snap_ret

    def poll(self, task_id=None, since_id=0, limit=500):
        self.polls.append((task_id, since_id, limit))
        return self.poll_ret


class FakeQueue:
    """Очередь-двойник (как в M1): пишет вызовы, отдаёт заранее заданный ответ."""

    def __init__(self, task=None, raise_exc=None, has_claim_task=True):
        self.calls = []
        self.task = task
        self.raise_exc = raise_exc
        if not has_claim_task:
            self.claim_task = None

    def claim_task(self, task_id, worker_id=None, lease_sec=300):
        self.calls.append(("claim_task", task_id, worker_id, lease_sec))
        if self.raise_exc:
            raise self.raise_exc
        return self.task

    def claim_next(self, worker_id=None, lease_sec=300):
        self.calls.append(("claim_next", worker_id, lease_sec))
        if self.raise_exc:
            raise self.raise_exc
        return self.task

    def finish(self, task_id, status, result_tail=None, error=None, note=None):
        self.calls.append(("finish", task_id, status, error))
        return True


class FakeAgentConfig:
    def __init__(self):
        self.model = "fake-model"
        self.max_steps = 20
        self.max_tokens = 4096
        self.max_context_tokens = 450000
        self.rag_enabled = True
        self.rag_top_k = 5
        self.rerank_enabled = False
        self.api_base = "http://127.0.0.1:1/v1"
        self.api_token = "sk-****"
        self.workdirs = []

    @classmethod
    def from_dict(cls, cfg, model=None, workdirs=None):
        c = cls()
        c.model = model or "fake-model"
        c.workdirs = list(workdirs or [])
        return c


class FakeStore:
    """Минимальный Store: неизвестные методы -> no-op (поток не падает)."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.sessions = []

    def create_session(self, model, task=None, workdirs=None, max_steps=None,
                       config_json=None):
        self.sessions.append({"model": model, "task": task,
                              "config_json": config_json})
        return "sess-1"

    def session_usage(self, sid):
        return {"rub": 0.0}

    def __getattr__(self, name):          # set_session_status и т.п. -> no-op
        return lambda *a, **k: None


class FakeLoop:
    def __init__(self, *a, **kw):
        self.kw = kw

    def run(self, task, session_id):
        return None


class FakeSvc:
    def __init__(self):
        self.cfg = {"agent": {"model": "fake-model"}}
        self.logs = []

    def log(self, msg, level="INFO"):
        self.logs.append(msg)


def make_api(mod, dispatcher=None, queue_obj=None, queue_factory=None):
    """Экземпляр AgentApiMixin с фейковым окружением (без tkinter/сети/sqlite)."""
    mod.HAVE_AGENT = True
    mod.AgentConfig = FakeAgentConfig
    mod.Store = FakeStore
    mod.AgentLoop = FakeLoop
    fake_budget = types.ModuleType("s4_budget")
    fake_budget.make_from_store = lambda store, tid, sid: {"budget_for": tid, "sid": sid}
    sys.modules["s4_budget"] = fake_budget

    class Api(mod.AgentApiMixin):
        pass

    api = Api()
    api._init_agent_state()
    api.svc = FakeSvc()
    api._make_agent_api_client = lambda cfg: object()
    if queue_factory is not None:
        api._make_queue = queue_factory
    elif queue_obj is not None:
        api._make_queue = lambda config=None: queue_obj
    if dispatcher is not None:
        # подменяем ленивый синглтон: (dispatcher, message)
        api._get_dispatcher = lambda config=None, level=None: (dispatcher, None)
    return api


# --------------------------------------------------------------------------- #
# (h) чистые хелперы M2 (без UI/сети/БД)
# --------------------------------------------------------------------------- #
def test_helpers(mod):
    check("h1: _m2_level_of из config",
          mod._m2_level_of({"level": "high"}) == "high")
    check("h2: _m2_level_of алиас medium -> mid",
          mod._m2_level_of({"level": "MEDIUM"}) == "mid")
    check("h3: _m2_level_of из cfg.engine.level",
          mod._m2_level_of({}, {"engine": {"level": "mid"}}) == "mid")
    check("h4: _m2_level_of приоритет config над cfg",
          mod._m2_level_of({"level": "high"}, {"engine": {"level": "basic"}}) == "high")
    check("h5: _m2_level_of по умолчанию basic", mod._m2_level_of({}) == "basic")
    check("h6: _m2_level_of мусор -> basic", mod._m2_level_of({"level": "turbo"}) == "basic")
    check("h7: _m2_max_parallel basic=1", mod._m2_max_parallel("basic") == 1)
    check("h8: _m2_max_parallel mid=2", mod._m2_max_parallel("mid") == 2)
    check("h9: _m2_max_parallel high=3", mod._m2_max_parallel("high") == 3)
    check("h10: _m2_max_parallel medium -> 2", mod._m2_max_parallel("medium") == 2)
    check("h11: _m2_max_parallel неизвестный -> 1", mod._m2_max_parallel("zzz") == 1)
    check("h12: queue_enabled по умолчанию True", mod._m2_queue_enabled({}) is True)
    check("h13: queue_enabled engine.queue=False -> False",
          mod._m2_queue_enabled({"engine": {"queue": False}}) is False)
    check("h14: queue_enabled из cfg.engine",
          mod._m2_queue_enabled({}, {"engine": {"queue": False}}) is False)
    check("h15: queue_enabled queue=True -> True",
          mod._m2_queue_enabled({"engine": {"queue": True}}) is True)
    check("h16: _m2_pending_key с task_id",
          mod._m2_pending_key("7", "tc1") == ("7", "tc1"))
    check("h17: _m2_pending_key без task_id -> (None, tc)",
          mod._m2_pending_key(None, "tc1") == (None, "tc1"))
    check("h18: _m2_pending_key пустая строка -> (None, tc)",
          mod._m2_pending_key("  ", "tc1") == (None, "tc1"))
    p = {("7", "tc1"): {"n": 7}, ("8", "tc1"): {"n": 8}}
    check("h19: pick с task_id -> точное попадание",
          mod._m2_pick_pending_key(p, "tc1", "8") == ("8", "tc1"))
    check("h20: pick с чужим task_id -> None (не снимает чужое)",
          mod._m2_pick_pending_key(p, "tc1", "99") is None)
    check("h21: pick без task_id -> единственный/первый по порядку",
          mod._m2_pick_pending_key(p, "tc1") == ("7", "tc1"))
    check("h22: pick старого формата ключа (str)",
          mod._m2_pick_pending_key({"tc9": 1}, "tc9") == "tc9")
    check("h23: pick отсутствующего -> None", mod._m2_pick_pending_key(p, "nope") is None)
    check("h24: pick не-dict -> None", mod._m2_pick_pending_key(None, "x") is None)


# --------------------------------------------------------------------------- #
# (a) agent_start БЕЗ task_id -> submit в диспетчер (guard снят)
# --------------------------------------------------------------------------- #
def test_enqueue(mod):
    disp = FakeDispatcher(max_parallel=3,
                          snap_ret={"running": True, "n_active": 2, "active": []})
    api = make_api(mod, dispatcher=disp)
    res = api.agent_start("m", ["C:/tmp"], "сделай отчёт", {"level": "high"})
    check("a1: ok=True (guard «агент уже работает» снят)",
          res.get("ok") is True, str(res))
    check("a2: queued=True", res.get("queued") is True, str(res))
    check("a3: task_id из submit", res.get("task_id") == 101, str(res))
    check("a4: session_id=None (сессию создаёт воркер диспетчера)",
          res.get("session_id") is None, str(res))
    check("a5: max_parallel=3 для high", res.get("max_parallel") == 3, str(res))
    check("a6: level в ответе", res.get("level") == "high", str(res))
    check("a7: n_active из диспетчера", res.get("n_active") == 2, str(res))
    check("a8: submit вызван 1 раз с prompt/level",
          len(disp.submits) == 1 and disp.submits[0]["prompt"] == "сделай отчёт"
          and disp.submits[0]["level"] == "high", str(disp.submits))
    check("a9: title = усечённый prompt",
          disp.submits[0]["title"] == "сделай отчёт", str(disp.submits))
    check("a10: свой поток НЕ создавался (только диспетчер)",
          api._agent_worker is None, str(api._agent_worker))
    check("a11: _agent_running не выставляется UI-мостом",
          api._agent_running is False, str(api._agent_running))
    r_empty = api.agent_start("m", ["C:/tmp"], "   ", {})
    check("a12: пустая задача -> ok=False 'введите задачу'",
          r_empty.get("ok") is False and "введите задачу" in r_empty.get("message", ""),
          str(r_empty))
    r_wd = api.agent_start("m", [], "задача", {})
    check("a13: без workdirs -> ok=False",
          r_wd.get("ok") is False and "каталог" in r_wd.get("message", ""), str(r_wd))

    # приоритет/бюджет пробрасываются в enqueue
    d2 = FakeDispatcher()
    api2 = make_api(mod, dispatcher=d2)
    api2.agent_start("m", ["C:/tmp"], "t", {"priority": 1, "max_cost_rub": 5,
                                            "max_minutes": 10})
    check("a14: priority/max_cost_rub/max_minutes -> в submit",
          d2.submits[0].get("priority") == 1
          and d2.submits[0].get("max_cost_rub") == 5
          and d2.submits[0].get("max_minutes") == 10, str(d2.submits))


# --------------------------------------------------------------------------- #
# (b) 3 запуска подряд -> 3 submit в ОДИН диспетчер; basic -> max_parallel=1
# --------------------------------------------------------------------------- #
def test_parallel_gate(mod):
    disp = FakeDispatcher(max_parallel=3,
                          snap_ret={"running": True, "n_active": 3, "active": []})
    api = make_api(mod, dispatcher=disp)
    ids = [api.agent_start("m", ["C:/tmp"], "задача %d" % i, {"level": "high"})
           for i in range(1, 4)]
    check("b1: 3 запуска -> 3 раза ok=True (guard снят)",
          all(r.get("ok") is True for r in ids), str(ids))
    check("b2: 3 разных task_id",
          len({r["task_id"] for r in ids}) == 3, str(ids))
    check("b3: submit == 3 (очередь как единственный вход)",
          len(disp.submits) == 3, str(disp.submits))
    check("b4: max_parallel=3 (high, 1-я компонента MODE_MAX)",
          all(r.get("max_parallel") == 3 for r in ids), str(ids))
    check("b5: диспетчер-синглтон не пересоздаётся (1 объект на процесс)",
          api._agent_dispatcher is disp, str(api._agent_dispatcher))

    # basic -> строго 1 (регресс S7)
    d1 = FakeDispatcher(max_parallel=1, snap_ret={"n_active": 1, "active": []})
    api1 = make_api(mod, dispatcher=d1)
    r1 = api1.agent_start("m", ["C:/tmp"], "одна", {"level": "basic"})
    check("b6: basic -> max_parallel=1", r1.get("max_parallel") == 1, str(r1))

    # mid -> 2 (через cfg.engine.level)
    d2 = FakeDispatcher(max_parallel=2, snap_ret={"n_active": 2, "active": []})
    api2 = make_api(mod, dispatcher=d2)
    api2.svc.cfg = {"agent": {"model": "fake-model"}, "engine": {"level": "mid"}}
    r2 = api2.agent_start("m", ["C:/tmp"], "две", {})
    check("b7: cfg.engine.level=mid -> max_parallel=2",
          r2.get("level") == "mid" and r2.get("max_parallel") == 2, str(r2))

    # смена уровня на живом синглоне (best-effort sync)
    r3 = api2.agent_start("m", ["C:/tmp"], "три", {"level": "high"})
    check("b8: смена уровня mid->high обновляет max_parallel",
          r3.get("max_parallel") == 3 and int(d2.max_parallel) == 3,
          "%s / disp=%s" % (r3, d2.max_parallel))


# --------------------------------------------------------------------------- #
# (c) ветка «без очереди»: guard НА МЕСТЕ, диспетчер НЕ поднимается
# --------------------------------------------------------------------------- #
def test_no_queue_branch(mod):
    def boom_dispatcher(config=None, level=None):
        raise AssertionError("в ветке «без очереди» диспетчер поднимать нельзя")

    api = make_api(mod)
    api._get_dispatcher = boom_dispatcher
    api._agent_running = True                      # «агент уже работает»
    res = api.agent_start("m", ["C:/tmp"], "задача", {"engine": {"queue": False}})
    check("c1: engine.queue=False -> guard «агент уже работает»",
          res.get("ok") is False and "уже работает" in res.get("message", ""),
          str(res))
    check("c2: guard не трогает диспетчер", api._agent_dispatcher is None)

    def boom_queue(config=None):
        raise AssertionError("очередь НЕ должна вызываться без task_id")

    api._agent_running = False
    api._make_queue = boom_queue
    res2 = api.agent_start("m", ["C:/tmp"], "задача",
                           {"engine": {"queue": False}, "max_steps": 3})
    check("c3: свободный запуск без очереди -> ok=True",
          res2.get("ok") is True, str(res2))
    check("c4: session_id сохранён (0.5.x)",
          res2.get("session_id") == "sess-1", str(res2))
    check("c5: queued=False (одиночный запуск)",
          res2.get("queued") is False, str(res2))
    check("c6: очередь не вызвана", api._agent_queue is None, str(api._agent_queue))
    check("c7: поток ровно 1 (daemon)",
          api._agent_worker is not None and api._agent_worker.daemon is True,
          str(api._agent_worker))
    if api._agent_worker is not None:
        api._agent_worker.join(timeout=5)
        check("c8: поток завершился, _agent_running=False",
              not api._agent_worker.is_alive() and api._agent_running is False,
              str(api._agent_running))
    else:
        check("c8: поток завершился, _agent_running=False", False, "worker=None")


# --------------------------------------------------------------------------- #
# (d) M1-регресс: явный task_id -> claim_task/claim_next (UI 0.6.0-M1 жив)
# --------------------------------------------------------------------------- #
def test_m1_regression(mod):
    q = FakeQueue(task={"id": 7, "prompt": "из очереди", "status": "in_progress"})
    api = make_api(mod, queue_obj=q)
    res = api.agent_start("m", ["C:/tmp"], "", {}, task_id=7)
    check("d1: task_id -> ok=True (путь M1 сохранён)",
          res.get("ok") is True, str(res))
    check("d2: claim_task(7) вызван",
          any(c[0] == "claim_task" and c[1] == 7 for c in q.calls), str(q.calls))
    check("d3: task_id в ответе", res.get("task_id") == "7", str(res))
    check("d4: queued=False (свой поток, не диспетчер)",
          res.get("queued") is False, str(res))
    check("d5: бюджет S4 создан для '7'",
          isinstance(api._agent_budget, dict)
          and api._agent_budget.get("budget_for") == "7", str(api._agent_budget))
    check("d6: диспетчер НЕ поднят (обратная совместимость M1)",
          api._agent_dispatcher is None, str(api._agent_dispatcher))
    if api._agent_worker is not None:
        api._agent_worker.join(timeout=5)

    # auto -> claim_next
    q2 = FakeQueue(task={"id": 21, "prompt": "auto", "status": "in_progress"})
    api2 = make_api(mod, queue_obj=q2)
    res2 = api2.agent_start("m", ["C:/tmp"], "задача", {}, task_id="auto")
    check("d7: task_id='auto' -> claim_next",
          res2.get("ok") is True
          and any(c[0] == "claim_next" for c in q2.calls), str(q2.calls))
    if api2._agent_worker is not None:
        api2._agent_worker.join(timeout=5)

    # занятая задача -> ok=False, поток не поднят
    q3 = FakeQueue(task=None)
    api3 = make_api(mod, queue_obj=q3)
    res3 = api3.agent_start("m", ["C:/tmp"], "задача", {}, task_id=99)
    check("d8: занятая/нет задачи -> ok=False, поток не поднят",
          res3.get("ok") is False and api3._agent_worker is None, str(res3))

    # сбой ПОСЛЕ claim -> finish(failed), задача не висит in_progress
    q4 = FakeQueue(task={"id": 33, "prompt": "p", "status": "in_progress"})
    api4 = make_api(mod, queue_obj=q4)
    real_store = mod.Store

    def bad_store(db_path):
        raise RuntimeError("disk full")

    mod.Store = bad_store
    res4 = api4.agent_start("m", ["C:/tmp"], "задача", {}, task_id=33)
    mod.Store = real_store
    check("d9: сбой после claim -> ok=False", res4.get("ok") is False, str(res4))
    check("d10: сбой после claim -> finish(33,'failed')",
          any(c[0] == "finish" and c[1] == 33 and c[2] == "failed"
              for c in q4.calls), str(q4.calls))


# --------------------------------------------------------------------------- #
# (e) agent_poll: старые ключи + новые; события диспетчера с task_id
# --------------------------------------------------------------------------- #
def test_poll(mod):
    disp = FakeDispatcher(
        max_parallel=3,
        snap_ret={"running": True, "n_active": 2, "active": [{"task_id": 55}]},
        poll_ret={
            "events": [{"type": "token", "text": "привет"},
                       {"type": "done", "task_id": 55}],
            "tasks": [{"id": 55, "status": "in_progress"}],
            "max_parallel": 3,
            "since_id": 7,
        })
    api = make_api(mod)
    api._agent_dispatcher = disp
    r = api.agent_poll(task_id=55, since_id=3)
    check("e1: старые ключи сохранены",
          all(k in r for k in ("events", "running", "status", "usage", "error")),
          str(sorted(r.keys())))
    check("e2: новые ключи M2 добавлены",
          all(k in r for k in ("tasks", "max_parallel", "n_active", "since_id")),
          str(sorted(r.keys())))
    check("e3: poll(task_id=55, since_id=3) ушёл в диспетчер",
          bool(disp.polls) and disp.polls[-1][0] == 55 and disp.polls[-1][1] == 3,
          str(disp.polls))
    check("e4: 2 события из диспетчера", len(r["events"]) == 2, str(r["events"]))
    check("e5: каждое событие с task_id (подстановка из запроса)",
          all(e.get("task_id") == 55 for e in r["events"]), str(r["events"]))
    check("e6: running=True по n_active", r["running"] is True, str(r["running"]))
    check("e7: status='running'", r["status"] == "running", str(r["status"]))
    check("e8: tasks прокинуты",
          r["tasks"] == [{"id": 55, "status": "in_progress"}], str(r["tasks"]))
    check("e9: max_parallel=3", r["max_parallel"] == 3, str(r["max_parallel"]))
    check("e10: n_active=2", r["n_active"] == 2, str(r["n_active"]))
    check("e11: since_id из диспетчера (курсор без потерь)",
          r["since_id"] == 7, str(r["since_id"]))

    # без диспетчера — прежний путь M1 (дренаж self._agent_events)
    api2 = make_api(mod)
    api2._agent_events.put({"type": "log", "text": "x"})
    r2 = api2.agent_poll()
    check("e12: без диспетчера — старый дренаж работает",
          len(r2["events"]) == 1 and r2["events"][0]["type"] == "log",
          str(r2["events"]))
    check("e13: без диспетчера running=False/status=idle",
          r2["running"] is False and r2["status"] == "idle", str(r2["status"]))
    check("e14: без диспетчера tasks=[]/n_active=0",
          r2["tasks"] == [] and r2["n_active"] == 0, str(r2))
    check("e15: без диспетчера since_id = переданный",
          r2["since_id"] == 0, str(r2["since_id"]))

    # исключение poll -> не летит наружу, попадает в error
    class BadDisp(FakeDispatcher):
        def poll(self, task_id=None, since_id=0, limit=500):
            raise RuntimeError("boom")

    api3 = make_api(mod)
    api3._agent_dispatcher = BadDisp()
    r3 = api3.agent_poll()
    check("e16: исключение poll -> ответ с error (UI не падает)",
          "boom" in (r3.get("error") or ""), str(r3.get("error")))


# --------------------------------------------------------------------------- #
# (f) agent_stop: все / одна задача
# --------------------------------------------------------------------------- #
def test_stop(mod):
    disp = FakeDispatcher(
        max_parallel=3,
        snap_ret={"running": True, "n_active": 2,
                  "active": [{"task_id": 55}, {"task_id": 56}]},
        cancel_map={55: True, 56: False, 99: False})
    api = make_api(mod)
    api._agent_dispatcher = disp
    r = api.agent_stop()                       # backward-compat 0.5.x: без аргумента
    check("f1: stop(None) -> ok=True", r.get("ok") is True, str(r))
    check("f2: stop(None) -> stop_ev поднят (0.5.x-поток)",
          api._agent_stop.is_set() is True)
    check("f3: stop(None) -> canceled только реально отменённые",
          r.get("canceled") == [55], str(r))
    check("f4: cancel вызван по обеим активным задачам",
          sorted(disp.cancels) == [55, 56], str(disp.cancels))

    r2 = api.agent_stop(55)
    check("f5: stop(task_id) -> ровно одна",
          r2.get("ok") is True and r2.get("canceled") == [55]
          and r2.get("task_id") == 55, str(r2))

    r3 = api.agent_stop(99)                    # cancel -> False
    check("f6: cancel=False -> ok=False, canceled=[]",
          r3.get("ok") is False and r3.get("canceled") == [], str(r3))

    class BadDisp(FakeDispatcher):
        def cancel(self, task_id):
            raise RuntimeError("sqlite locked")

    api2 = make_api(mod)
    api2._agent_dispatcher = BadDisp()
    r4 = api2.agent_stop(7)
    check("f7: исключение cancel -> ok=False (не летит)",
          r4.get("ok") is False and "sqlite locked" in r4.get("message", ""),
          str(r4))

    api3 = make_api(mod)                       # диспетчера нет
    r5 = api3.agent_stop(7)
    check("f8: без диспетчера stop(task_id) -> ok=False + message",
          r5.get("ok") is False and "не поднят" in r5.get("message", ""), str(r5))
    r6 = api3.agent_stop()
    check("f9: без диспетчера stop(None) -> ok=True, canceled=[] (0.5.x)",
          r6.get("ok") is True and r6.get("canceled") == [], str(r6))


# --------------------------------------------------------------------------- #
# (g) agent_tasks (снимок для карточек UI, M5)
# --------------------------------------------------------------------------- #
def test_tasks(mod):
    snap = {"running": True, "max_parallel": 3, "n_active": 2,
            "active": [{"task_id": 55, "status": "running"}],
            "queued": 4, "done": 1, "failed": 0, "canceled": 0}
    disp = FakeDispatcher(max_parallel=3, snap_ret=snap)
    api = make_api(mod)
    api._agent_dispatcher = disp
    r = api.agent_tasks()
    check("g1: agent_tasks -> snapshot() как есть",
          r == snap and disp.snapshots == 1, str(r))
    api2 = make_api(mod)
    r2 = api2.agent_tasks()
    check("g2: без диспетчера -> dict с message (UI не падает)",
          isinstance(r2, dict) and "не поднят" in r2.get("message", ""), str(r2))

    class BadDisp(FakeDispatcher):
        def snapshot(self):
            raise RuntimeError("boom")

    api3 = make_api(mod)
    api3._agent_dispatcher = BadDisp()
    r3 = api3.agent_tasks()
    check("g3: исключение snapshot -> dict с error (не летит)",
          isinstance(r3, dict) and "boom" in r3.get("error", ""), str(r3))


# --------------------------------------------------------------------------- #
# (i) толерантность: движок 0.6.0 недоступен / submit бросает
# --------------------------------------------------------------------------- #
def test_tolerant(mod):
    # настоящий _get_dispatcher: очередь недоступна -> ok=False, без исключения
    def no_queue(config=None):
        raise ImportError("каталог v05_dev не найден")

    api = make_api(mod, queue_factory=no_queue)
    crashed = False
    try:
        res = api.agent_start("m", ["C:/tmp"], "задача", {})
    except Exception as e:
        res, crashed = {"exc": repr(e)}, True
    check("i1: движок недоступен -> ok=False (исключений наружу нет)",
          crashed is False and res.get("ok") is False, str(res))
    check("i2: внятное message (движок/очередь недоступны)",
          bool(res.get("message")), str(res))
    check("i3: диспетчер не создан, поток не поднят",
          api._agent_dispatcher is None and api._agent_worker is None)

    disp = FakeDispatcher(submit_exc=RuntimeError("database is locked"))
    api2 = make_api(mod, dispatcher=disp)
    res2 = api2.agent_start("m", ["C:/tmp"], "задача", {})
    check("i4: submit бросает -> ok=False, текст ошибки виден",
          res2.get("ok") is False and "database is locked" in res2.get("message", ""),
          str(res2))
    check("i5: UI-мост не помечен запущенным", api2._agent_running is False)


# --------------------------------------------------------------------------- #
# (j) гонка confirm (§Б.1.2 п.3): ключ (task_id, tool_call_id)
# --------------------------------------------------------------------------- #
def test_confirm_race(mod):
    api = make_api(mod)
    def mk():
        return {"event": threading.Event(), "allow": False, "decision": None,
                "name": "shell", "args": {}, "deadline": None}
    api._agent_pending[("7", "tc1")] = mk()
    api._agent_pending[("8", "tc1")] = mk()

    r = api.tool_confirm("tc1", True, "once", task_id="8")
    check("j1: task_id -> точное попадание",
          r.get("ok") is True and r.get("task_id") == "8", str(r))
    check("j2: снята ровно запись задачи 8",
          api._agent_pending.get(("8", "tc1")) is None
          and ("7", "tc1") in api._agent_pending,
          str(sorted(map(str, api._agent_pending))))
    check("j3: чужой pending не тронут",
          api._agent_pending[("7", "tc1")]["allow"] is False)

    r2 = api.tool_confirm("tc1", True, "always")     # старый UI: без task_id
    check("j4: без task_id -> единственный/первый pending",
          r2.get("ok") is True and ("7", "tc1") not in api._agent_pending, str(r2))

    r3 = api.tool_confirm("tc1", True)               # уже пусто
    check("j5: повторный ответ -> already=True (кнопка не «ломается»)",
          r3.get("ok") is True and r3.get("already") is True, str(r3))

    r4 = api.tool_confirm("tcX", True, "bad-value")  # невалидный decision
    check("j6: невалидный decision -> ok (сводится к once), без падения",
          r4.get("ok") is True, str(r4))

    # сквозная проверка: confirm_cb из «потока задачи» ждёт СВОЙ ключ
    api2 = make_api(mod)
    out = {}

    def worker_thread():
        cb = api2._make_confirm_cb("42")
        out["res"] = cb("tcZ", "shell", {"cmd": "ls"})

    th = threading.Thread(target=worker_thread, daemon=True)
    th.start()
    key = ("42", "tcZ")
    for _ in range(200):
        if key in api2._agent_pending:
            break
        threading.Event().wait(0.02)
    check("j7: confirm_cb зарегистрировал (task_id, tool_call_id)",
          key in api2._agent_pending,
          str(sorted(map(str, api2._agent_pending))))
    ans = api2.tool_confirm("tcZ", True, "session", task_id="42")
    th.join(timeout=5)
    check("j8: confirm разблокировал свой поток (res=True)",
          (not th.is_alive()) and out.get("res") is True, str(out))
    check("j9: decision/session возвращены UI",
          ans.get("ok") is True and ans.get("decision") == "session", str(ans))


# --------------------------------------------------------------------------- #
def main():
    if not os.path.exists(MOD_PATH):
        print("FAIL  модуль не найден: %s" % MOD_PATH)
        return 1
    mod = load_module()
    print("модуль: %s" % MOD_PATH)
    test_helpers(mod)
    test_enqueue(mod)
    test_parallel_gate(mod)
    test_no_queue_branch(mod)
    test_m1_regression(mod)
    test_poll(mod)
    test_stop(mod)
    test_tasks(mod)
    test_tolerant(mod)
    test_confirm_race(mod)
    total = len(PASS) + len(FAIL)
    print("\n" + "=" * 60)
    for name, detail in FAIL:
        print("  FAIL: %s  [%s]" % (name, detail))
    print("ИТОГО: %d/%d PASS, %d FAIL" % (len(PASS), total, len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())

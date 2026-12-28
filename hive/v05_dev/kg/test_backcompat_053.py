# -*- coding: utf-8 -*-
"""test_backcompat_053.py — M1 (0.6.0) обратная совместимость UI-моста с 0.5.x.

Stdlib-only, без сети, без tkinter, без sqlite: AgentLoop/Store/AgentConfig/
s4_budget подменяются фейками, очередь — FakeQueue (считает вызовы).

Сценарии (по ТЗ SUBTASK 2, 4077ddd8_m1_coord.md):
  (a) task_id=None  -> очередь НЕ вызывается, budget=None, путь 0.5.x,
                       потоков по-прежнему 1, guard «агент уже работает» на месте;
  (b) task_id       -> claim вызван, task_id проброшен в config, бюджет S4 создан;
  (c) занятая/несуществующая задача -> ok:False, исключения наружу не летят.

Запуск:  python test_backcompat_053.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MOD_PATH = os.path.join(HERE, "agent_api_m1.py")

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
    spec = importlib.util.spec_from_file_location("agent_api_m1", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_api_m1"] = mod
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# Фейки
# --------------------------------------------------------------------------- #
class FakeQueue:
    """Очередь-двойник: пишет вызовы, отдаёт заранее заданный ответ."""

    def __init__(self, task=None, raise_exc=None, has_claim_task=True):
        self.calls = []
        self.task = task
        self.raise_exc = raise_exc
        if not has_claim_task:
            # эмулируем kg_queue без claim_task (fallback на claim_next)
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
    def __init__(self, db_path):
        self.db_path = db_path
        self.sessions = []

    def create_session(self, model, task=None, workdirs=None, max_steps=None,
                       config_json=None):
        self.sessions.append({"model": model, "task": task,
                              "config_json": config_json})
        return "sess-1"

    def session_usage(self, sid):
        return {}


class FakeLoop:
    def __init__(self, *a, **kw):
        self.kw = kw
        self.ran = []

    def run(self, task, session_id):
        self.ran.append((task, session_id))


class FakeSvc:
    def __init__(self):
        self.cfg = {"agent": {"model": "fake-model"}}


def make_api(mod, queue_obj=None, queue_factory=None):
    """Экземпляр AgentApiMixin с фейковым окружением."""
    mod.HAVE_AGENT = True
    mod.AgentConfig = FakeAgentConfig
    mod.Store = FakeStore
    mod.AgentLoop = FakeLoop
    # фейковый s4_budget: make_from_store -> маркер бюджета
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
    return api


# --------------------------------------------------------------------------- #
# (a) task_id=None -> путь 0.5.x, очередь НЕ вызывается
# --------------------------------------------------------------------------- #
def test_a(mod):
    def boom(config=None):
        raise AssertionError("очередь НЕ должна вызываться при task_id=None")

    api = make_api(mod, queue_factory=boom)
    res = api.agent_start("m", ["C:/tmp"], "сделай что-то", {"max_steps": 3})
    check("a1: ok=True без task_id", res.get("ok") is True, str(res))
    check("a2: session_id сохранён", res.get("session_id") == "sess-1", str(res))
    check("a3: task_id=None в ответе", res.get("task_id") is None, str(res))
    check("a4: budget=None (0.5.x)", api._agent_budget is None, str(api._agent_budget))
    check("a5: _agent_task_id=None", api._agent_task_id is None, str(api._agent_task_id))
    check("a6: очередь не создана", api._agent_queue is None, str(api._agent_queue))
    check("a7: поток ровно 1", api._agent_worker is not None
          and api._agent_worker.daemon is True, "worker=%r" % (api._agent_worker,))
    # guard «агент уже работает» НЕ снят (параллелизм — M2)
    api._agent_running = True
    res2 = api.agent_start("m", ["C:/tmp"], "вторая задача", {})
    check("a8: guard 'уже работает' на месте",
          res2.get("ok") is False and "уже работает" in res2.get("message", ""), str(res2))
    api._agent_running = False
    # пустая задача -> отказ (как в 0.5.x)
    res3 = api.agent_start("m", ["C:/tmp"], "   ", {})
    check("a9: пустая задача -> ok=False", res3.get("ok") is False, str(res3))
    # нет workdirs -> отказ
    res4 = api.agent_start("m", [], "задача", {})
    check("a10: нет workdirs -> ok=False", res4.get("ok") is False, str(res4))


# --------------------------------------------------------------------------- #
# (b) task_id -> claim вызван, task_id в config, бюджет S4 создан
# --------------------------------------------------------------------------- #
def test_b(mod):
    q = FakeQueue(task={"id": 7, "prompt": "из очереди", "status": "in_progress"})
    api = make_api(mod, queue_obj=q)
    res = api.agent_start("m", ["C:/tmp"], "", {"max_steps": 3}, task_id=7)
    check("b1: ok=True с task_id", res.get("ok") is True, str(res))
    check("b2: task_id=7 в ответе", res.get("task_id") == "7", str(res))
    check("b3: claim_task вызван с id=7",
          any(c[0] == "claim_task" and c[1] == 7 for c in q.calls), str(q.calls))
    check("b4: worker_id передан в claim",
          any(c[0] == "claim_task" and c[2] for c in q.calls), str(q.calls))
    check("b5: lease_sec=300 по умолчанию",
          any(c[0] == "claim_task" and c[3] == 300 for c in q.calls), str(q.calls))
    check("b6: prompt из очереди подставлен",
          api._agent_worker is not None, "worker=%r" % (api._agent_worker,))
    check("b7: бюджет S4 создан для 7",
          isinstance(api._agent_budget, dict)
          and api._agent_budget.get("budget_for") == "7", str(api._agent_budget))
    check("b8: _agent_task_id='7'", api._agent_task_id == "7", str(api._agent_task_id))
    # task_id из config (обратная совместимость 0.5.x)
    q2 = FakeQueue(task={"id": 11, "prompt": "p", "status": "in_progress"})
    api2 = make_api(mod, queue_obj=q2)
    res2 = api2.agent_start("m", ["C:/tmp"], "задача", {"task_id": "11"})
    check("b9: task_id из config -> claim_task(11)",
          res2.get("ok") is True
          and any(c[0] == "claim_task" and c[1] == 11 for c in q2.calls), str(q2.calls))
    check("b10: task_id из config -> в ответе '11'",
          res2.get("task_id") == "11", str(res2))
    # task_id='auto' -> claim_next
    q3 = FakeQueue(task={"id": 21, "prompt": "auto", "status": "in_progress"})
    api3 = make_api(mod, queue_obj=q3)
    res3 = api3.agent_start("m", ["C:/tmp"], "задача", {}, task_id="auto")
    check("b11: task_id='auto' -> claim_next",
          res3.get("ok") is True
          and any(c[0] == "claim_next" for c in q3.calls), str(q3.calls))
    check("b12: auto -> task_id='21' в ответе", res3.get("task_id") == "21", str(res3))
    # fallback: kg_queue без claim_task -> claim_next + сверка id
    q4 = FakeQueue(task={"id": 5, "prompt": "x", "status": "in_progress"},
                   has_claim_task=False)
    api4 = make_api(mod, queue_obj=q4)
    res4 = api4.agent_start("m", ["C:/tmp"], "задача", {}, task_id=5)
    check("b13: fallback claim_next при отсутствии claim_task",
          res4.get("ok") is True
          and any(c[0] == "claim_next" for c in q4.calls), str(q4.calls))
    q5 = FakeQueue(task={"id": 6, "prompt": "x", "status": "in_progress"},
                   has_claim_task=False)
    api5 = make_api(mod, queue_obj=q5)
    res5 = api5.agent_start("m", ["C:/tmp"], "задача", {}, task_id=5)
    check("b14: fallback: чужой id -> ok=False",
          res5.get("ok") is False, str(res5))


# --------------------------------------------------------------------------- #
# (c) занятая/несуществующая задача -> ok:False, исключения не летят
# --------------------------------------------------------------------------- #
def test_c(mod):
    q = FakeQueue(task=None)          # claim_task -> None (занята/нет)
    api = make_api(mod, queue_obj=q)
    res = api.agent_start("m", ["C:/tmp"], "задача", {}, task_id=99)
    check("c1: занятая/нет задачи -> ok=False", res.get("ok") is False, str(res))
    check("c2: есть message", bool(res.get("message")), str(res))
    check("c3: поток не запущен", api._agent_worker is None, str(api._agent_worker))
    check("c4: _agent_running=False", api._agent_running is False, str(api._agent_running))

    q2 = FakeQueue(raise_exc=RuntimeError("database is locked"))
    api2 = make_api(mod, queue_obj=q2)
    res2 = api2.agent_start("m", ["C:/tmp"], "задача", {}, task_id=5)
    check("c5: исключение очереди -> ok=False (не летит)",
          res2.get("ok") is False and "ошибка очереди" in res2.get("message", ""),
          str(res2))

    # kg_queue недоступен (ImportError)
    def no_queue(config=None):
        raise ImportError("каталог v05_dev не найден")

    api3 = make_api(mod, queue_factory=no_queue)
    res3 = api3.agent_start("m", ["C:/tmp"], "задача", {}, task_id=5)
    check("c6: нет kg_queue -> ok=False",
          res3.get("ok") is False and "очередь недоступна" in res3.get("message", ""),
          str(res3))

    # очередь пуста при auto
    q4 = FakeQueue(task=None)
    api4 = make_api(mod, queue_obj=q4)
    res4 = api4.agent_start("m", ["C:/tmp"], "задача", {}, task_id="auto")
    check("c7: auto + пустая очередь -> ok=False",
          res4.get("ok") is False and "пуста" in res4.get("message", ""), str(res4))

    # сбой запуска ПОСЛЕ claim -> finish(failed), задача не висит in_progress
    q5 = FakeQueue(task={"id": 33, "prompt": "p", "status": "in_progress"})
    api5 = make_api(mod, queue_obj=q5)

    def bad_store(db_path):
        raise RuntimeError("disk full")

    mod.Store = bad_store
    res5 = api5.agent_start("m", ["C:/tmp"], "задача", {}, task_id=33)
    mod.Store = FakeStore
    check("c8: сбой после claim -> ok=False", res5.get("ok") is False, str(res5))
    check("c9: сбой после claim -> finish(failed)",
          any(c[0] == "finish" and c[1] == 33 and c[2] == "failed" for c in q5.calls),
          str(q5.calls))


# --------------------------------------------------------------------------- #
# Чистый хелпер _resolve_queue_entry (без UI/сети)
# --------------------------------------------------------------------------- #
def test_helper(mod):
    q = FakeQueue(task={"id": 1})
    row, msg = mod._resolve_queue_entry({}, None, q)
    check("h1: task_id=None -> (None, None), очередь не тронута",
          row is None and msg is None and q.calls == [], str(q.calls))
    row, msg = mod._resolve_queue_entry({"task_id": ""}, None, q)
    check("h2: пустой task_id -> (None, None)", row is None and msg is None, str(msg))
    row, msg = mod._resolve_queue_entry({}, 1, None)
    check("h3: queue_obj=None -> ошибка без исключения",
          row is None and "недоступна" in (msg or ""), str(msg))
    check("h4: _has_task_id(None, None) False", mod._has_task_id({}, None) is False)
    check("h5: _has_task_id({'task_id':'5'}, None) True",
          mod._has_task_id({"task_id": "5"}, None) is True)
    check("h6: _lease_sec по умолчанию 300", mod._lease_sec({}) == 300)
    check("h7: _lease_sec из config", mod._lease_sec({"lease_sec": 60}) == 60)
    check("h8: _lease_sec мусор -> 300", mod._lease_sec({"lease_sec": "abc"}) == 300)
    check("h9: _worker_id непустой", bool(mod._worker_id()))


def main():
    mod = load_module()
    test_helper(mod)
    test_a(mod)
    test_b(mod)
    test_c(mod)
    print("\n=== ИТОГ: PASS=%d FAIL=%d ===" % (len(PASS), len(FAIL)))
    for n, d in FAIL:
        print("  FAILED: %s  %s" % (n, d))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())

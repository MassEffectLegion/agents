# -*- coding: utf-8 -*-
"""test_limits_off_v0917.py — P5 (БАГ, критично): лимиты при limits_enabled=false.

Проверяем ПОВЕДЕНИЕ цикла AgentLoop, а не наличие константы:
  - limits_enabled=False: цикл НЕ останавливается на 20 шагах
    (steps_used >= 25, stop_reason != 'max_steps');
  - limits_enabled=True, max_steps=5: стоп ровно на 5, stop_reason == 'max_steps'.

Мок LLM отдаёт 25 последовательных tool-call'ов (по одному на шаг), затем
финальный ответ. Инструмент — 'noop' (заглушка в callables), подтверждений не
требует. Store — мок, принимающий *args/**kwargs (сигнатуры не важны).

Запуск: python v05_dev/test_limits_off_v0917.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0. На HEAD без P5 краснеет (стоп на 20).
"""
import json
import os
import queue
import sys
import threading

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

PASS, FAIL = [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" | " + str(extra)[:130]) if extra else ""))


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class MockApi:
    """Мок LLM: первые n_tool шагов — tool_call 'noop', затем финальный ответ."""

    def __init__(self, n_tool=25):
        self.n_tool = n_tool
        self.calls = 0

    def post(self, path, json=None, timeout=None):
        self.calls += 1
        i = self.calls
        if i <= self.n_tool:
            msg = {"role": "assistant", "content": "",
                   "tool_calls": [{"id": "tc%d" % i, "type": "function",
                                   "function": {"name": "noop",
                                                "arguments": "{}"}}]}
            return _Resp({"choices": [{"message": msg,
                                       "finish_reason": "tool_calls"}],
                          "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                    "total_tokens": 2}})
        msg = {"role": "assistant", "content": "готово"}
        return _Resp({"choices": [{"message": msg, "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                "total_tokens": 2}})


class MockStore:
    """Мок Store: принимает любые аргументы, копит stop_reason/steps_used."""

    def __init__(self):
        self.stop_reason = None
        self.steps_used = None

    def load_messages(self, *a, **k):
        return []

    def append_message(self, *a, **k):
        return None

    def query_one(self, *a, **k):
        return 0

    def query_all(self, *a, **k):
        return []

    def execute(self, *a, **k):
        return None

    def append_usage(self, *a, **k):
        return None

    def start_tool_event(self, *a, **k):
        return 1

    def finish_tool_event(self, *a, **k):
        return None

    # 0.9.17 senior-fix (alfa rest#19): реальный Store (hive_agent/store.py) имеет
    # append_tool_event / create_session / update_session — мок их не имел, и цикл
    # падал на первом tool-call (AttributeError), маскируя результат теста.
    def append_tool_event(self, *a, **k):
        return 1

    def create_session(self, *a, **k):
        return "sess-1"

    def update_session(self, *a, **k):
        return None

    def get_session(self, *a, **k):
        return None

    def set_session_status(self, session_id, status, **kw):
        self.stop_reason = kw.get("stop_reason")
        self.steps_used = kw.get("steps_used")


def _make_cfg(limits_enabled, max_steps):
    from hive_agent.config import AgentConfig
    cfg = AgentConfig.from_dict({})
    cfg.model = "mock"
    cfg.temperature = 0.0
    cfg.max_tokens = 4096
    cfg.retry_max = 0
    cfg.retry_backoff = [0]
    cfg.request_timeout = 5
    cfg.rag_enabled = False
    cfg.max_context_tokens = 450000
    cfg.cycle_restart_percent = 0
    cfg.cycle_restart_tokens = 0
    cfg.task_mode = "longlive"
    cfg.confirm_tools = set()
    cfg.tools_allowed = []
    cfg.workdirs = []
    cfg.skill = ""
    cfg.max_tool_result_chars = 8000
    cfg.limits_enabled = limits_enabled
    cfg.max_steps = max_steps
    return cfg


def run_case(limits_enabled, max_steps, n_tool=25):
    import hive_agent.agent_loop as AL

    # изолируем от реального реестра инструментов и промтов
    AL.tools_registry.registry = lambda cfg: (
        [{"type": "function", "function": {"name": "noop", "parameters": {}}}],
        {"noop": lambda ctx, args: json.dumps({"ok": True})},
    )
    AL.AgentLoop._system_prompt = lambda self: "sys"
    AL.AgentLoop._quality_review_enabled = lambda self: False

    cfg = _make_cfg(limits_enabled, max_steps)
    store = MockStore()
    api = MockApi(n_tool=n_tool)
    events = queue.Queue()
    stop = threading.Event()

    loop = AL.AgentLoop(cfg, api, store, events, stop)
    loop.run("тестовая задача", "sess-1")
    return store.steps_used, store.stop_reason, api.calls


def main():
    print("== test_limits_off_v0917: repo=%s" % REPO)

    print("[1] limits_enabled=False -> НЕ стоп на 20")
    try:
        steps, reason, calls = run_case(False, 20, n_tool=25)
        chk("limits_off: steps_used >= 25", (steps or 0) >= 25, "steps=%s" % steps)
        chk("limits_off: stop_reason != 'max_steps'", reason != "max_steps",
            "reason=%s" % reason)
    except Exception as e:  # noqa: BLE001
        chk("limits_off: прогон без исключения", False, "%s: %s" % (type(e).__name__, e))

    print("[2] limits_enabled=True, max_steps=5 -> стоп на 5")
    try:
        steps, reason, calls = run_case(True, 5, n_tool=25)
        chk("limits_on: steps_used == 5", steps == 5, "steps=%s" % steps)
        chk("limits_on: stop_reason == 'max_steps'", reason == "max_steps",
            "reason=%s" % reason)
    except Exception as e:  # noqa: BLE001
        chk("limits_on: прогон без исключения", False, "%s: %s" % (type(e).__name__, e))

    print("PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

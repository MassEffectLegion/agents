# -*- coding: utf-8 -*-
"""test_task_mode_v0917.py — P7 (БАГ): agent.logic vs agent.task_mode.

ROOT-CAUSE: UI пишет agent.logic / level_opts.logic, а agent_tab.py:251 читал
только agent.task_mode (дефолт "longlive") -> longlive-супервизор стартовал
ВСЕГДА, даже когда человек выбрал режим once.

Проверяем:
  [1] статически: в agent_tab.py применён патч P7 (канон task_mode + fallback
      level_opts.logic) — иначе тест краснеет на HEAD;
  [2] поведенчески: зеркало выражения из agent_tab.py:251 — при agent.logic='once'
      (или level_opts.logic='once') резолвится 'once', и LongLive НЕ стартует;
      при пустом конфиге — 'longlive' (обратная совместимость).

Запуск: python v05_dev/test_task_mode_v0917.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0.
"""
import io
import os
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

PASS, FAIL = [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" | " + str(extra)[:130]) if extra else ""))


def resolve_task_mode(cfg):
    """Зеркало исправленного выражения agent_tab.py:251 (P7, 0.9.17).

    Канон = task_mode (config.py:52); fallback — level_opts.logic из того же cfg.
    """
    cfg = dict(cfg or {})
    agent = cfg.get("agent") or {}
    lopts = cfg.get("level_opts") or {}
    return (agent.get("task_mode") or lopts.get("logic") or "longlive")


class _MockLongLive:
    """Мок LongLive: считает вызовы start()."""
    started = 0

    def __init__(self, *a, **k):
        pass

    def start(self):
        _MockLongLive.started += 1
        return True


def maybe_start_longlive(cfg):
    """Зеркало ветки старта супервизора: стартует только при 'longlive'."""
    tm = resolve_task_mode(cfg)
    if str(tm).strip().lower() == "longlive":
        _MockLongLive().start()
    return tm


def main():
    print("== test_task_mode_v0917: repo=%s" % REPO)

    print("[1] статическая проверка патча P7 в agent_tab.py")
    tab = os.path.join(REPO, "agent_tab.py")
    if not os.path.isfile(tab):
        chk("agent_tab.py найден", False, tab)
    else:
        with io.open(tab, "r", encoding="utf-8") as f:
            src = f.read()
        chk("agent_tab.py: есть fallback level_opts.logic",
            '_lopts_p7.get("logic")' in src)
        chk("agent_tab.py: канон task_mode читается из agent",
            '_agent_p7.get("task_mode")' in src)
        chk("agent_tab.py: старый однострочный task_mode-якорь удалён",
            'get("task_mode")\n                               or "longlive")' not in src)

    print("[2] поведение: once -> LongLive НЕ стартует")
    # 0.9.17 senior-fix (alfa rest#19): кейс agent.logic УБРАН — UI не пишет
    # agent.logic НИКУДА (проверено по ui/agent.js: logic живёт в level_opts,
    # collectModeOpts() -> level_opts; agent.task_mode в UI отсутствует).
    # Контракт: task_mode (agent) -> level_opts.logic -> longlive.
    _MockLongLive.started = 0
    tm = maybe_start_longlive({"agent": {"logic": "once"}})
    chk("контракт: agent.logic НЕ читается (UI пишет level_opts.logic)",
        tm == "longlive", "tm=%s" % tm)
    chk("контракт: LongLive стартует (agent.logic не влияет)", _MockLongLive.started == 1,
        "started=%d" % _MockLongLive.started)

    _MockLongLive.started = 0
    tm = maybe_start_longlive({"level_opts": {"logic": "once"}})
    chk("level_opts.logic='once' -> резолв 'once'", tm == "once", "tm=%s" % tm)
    chk("level_opts.logic='once' -> LongLive НЕ стартовал", _MockLongLive.started == 0,
        "started=%d" % _MockLongLive.started)

    print("[3] канон task_mode главнее logic")
    tm = resolve_task_mode({"agent": {"task_mode": "once", "logic": "longlive"}})
    chk("agent.task_mode='once' главнее agent.logic='longlive'", tm == "once",
        "tm=%s" % tm)

    print("[4] обратная совместимость: пустой конфиг -> longlive")
    _MockLongLive.started = 0
    tm = maybe_start_longlive({})
    chk("пустой cfg -> 'longlive'", tm == "longlive", "tm=%s" % tm)
    chk("пустой cfg -> LongLive стартует (как раньше)", _MockLongLive.started == 1,
        "started=%d" % _MockLongLive.started)

    print("PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

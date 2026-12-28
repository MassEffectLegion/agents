# -*- coding: utf-8 -*-
"""test_level_opts_096b.py — расширение канона 0.9.6: ТРИ источника матрицы 2/4/4.

T1: kg_settings.MODE_MAX[m][1] (2/4/4)
T1b: kg_settings.set_level_models ИСПЫТАНИЕМ — basic workers=2 OK, basic 4 -> SettingsError,
     mid 4 OK, high 4 OK (раньше резала зашитая валидация 1/2/4 — key_bravo #1830)
T2: kg_level_opts.norm_level_opts клемп (basic 4->2)
T2b: согласованность поведения: norm клемпит; set_level_models отказывает (P1-UX от key_alfa:
     рекомендация — UI-фильтр селекта; сетить валидные значения можно без отказа)
"""
import importlib.util, os, sys

def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m

HERE = os.path.dirname(os.path.abspath(__file__))
SB_V05 = os.path.normpath(os.path.join(HERE, "..", "v05_dev"))

klo = load_module(os.path.join(HERE, "kg_level_opts.py"), "kg_level_opts")
kgs = load_module(os.path.join(SB_V05, "kg_settings.py"), "kg_settings")

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (("  " + detail) if detail else ""))

# T1: MODE_MAX
for lvl, w in [("basic", 2), ("mid", 4), ("high", 4)]:
    check("T1 %s MODE_MAX w==%d" % (lvl, w), kgs.MODE_MAX[lvl][1] == w, str(kgs.MODE_MAX[lvl]))
    check("T1 %s _MODE_MAX_COUNT==%d" % (lvl, w), klo._MODE_MAX_COUNT[lvl] == w)

# T1b: set_level_models испытанием (нужен объект с overrides + available_models)
class _S:
    def __init__(self):
        self.overrides = {}
        self.available_models = None
        self.cfg = {}
svc = _S()
E = kgs.SettingsError
def attempt(level, workers):
    try:
        ok = kgs.SettingsService.set_level_models(svc, level, "m1", "", workers, "parallel")
        return ("ok", ok)
    except E as e:
        return ("err", str(e))

st, d = attempt("basic", 2)
check("T1b basic 2 -> ok", st == "ok", str(d)[:80])
st, d = attempt("basic", 4)
check("T1b basic 4 -> SettingsError (макс 2)", st == "err", str(d)[:80])
st, d = attempt("mid", 4)
check("T1b mid 4 -> ok", st == "ok", str(d)[:80])
st, d = attempt("mid", 3)
check("T1b mid 3 -> ok", st == "ok", str(d)[:80])
st, d = attempt("high", 4)
check("T1b high 4 -> ok", st == "ok", str(d)[:80])

# T2: norm клемпы
for lvl, cnt, expect in [("basic", 2, 2), ("basic", 4, 2), ("mid", 9, 4), ("high", 9, 4)]:
    r = klo.norm_level_opts(lvl, {"workers": {"enabled": True, "count": cnt}})
    check("T2 %s count=%d -> %d" % (lvl, cnt, expect), r["workers"]["count"] == expect, str(r["workers"]))

print()
print("ИТОГО: %d/%d PASS, %d FAIL" % (len(PASS), len(PASS) + len(FAIL), len(FAIL)))
sys.exit(0 if not FAIL else 1)

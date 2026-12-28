# -*- coding: utf-8 -*-
"""test_level_opts_096.py — канон-тест матрицы 0.9.6 (d7152571: basic ≤2, mid ≤4, high ≤4).
Серия t1 = проверка инварианта NEW-T1 (kg_settings.MODE_MAX <-> kg_level_opts._MODE_MAX_COUNT) + NEW-T2 сквозной.
Запуск: python test_level_opts_096.py  (из каталога m2 песочницы или после применения патчей W1)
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
sys.path.insert(0, SB_V05)
kgs = load_module(os.path.join(SB_V05, "kg_settings.py"), "kg_settings")

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else FAIL) + name + (("  " + detail) if detail else ""))

# NEW-T1: инвариант синхронизации двух источников потолка воркеров
for lvl, exp_w in [("basic", 2), ("mid", 4), ("high", 4)]:
    mm = kgs.MODE_MAX[lvl]
    check("T1 %s MODE_MAX == (a=%d,w=%d)" % (lvl, mm[0], exp_w), mm[1] == exp_w, str(mm))
    check("T1 %s _MODE_MAX_COUNT == %d" % (lvl, exp_w), klo._MODE_MAX_COUNT[lvl] == exp_w,
          str(klo._MODE_MAX_COUNT))

# NEW-T2: сквозной set_modes-подобный сценарий — нормализация НЕ режет валид 2/4/4
for lvl, cnt, expect in [("basic", 2, 2), ("basic", 4, 2), ("mid", 4, 4), ("high", 4, 4)]:
    r = klo.norm_level_opts(lvl, {"workers": {"enabled": True, "count": cnt}})
    check("T2 %s count=%d -> %d" % (lvl, cnt, expect), r["workers"]["count"] == expect, str(r.get("workers")))

# t0-серия: базовая нормализация не сломана (обновлённая под 0.9.6 t0.13/t0.14)
r = klo.norm_level_opts("basic", {"models": {"agent": "m1"}, "workers": {"enabled": True, "count": 2}})
check("t0.13a basic workers 2 ok (0.9.6)", r["workers"]["enabled"] is True and r["workers"]["count"] == 2)
r = klo.norm_level_opts("basic", {"workers": {"enabled": True, "count": 4}})
check("t0.13b basic clamp 4 -> 2 (0.9.6)", r["workers"]["count"] == 2)
r = klo.norm_level_opts("mid", {"workers": {"enabled": True, "count": 9}})
check("t0.14 mid clamp 4 (0.9.6)", r["workers"]["count"] == 4)
r = klo.norm_level_opts("high", {"workers": {"enabled": True, "count": 9}})
check("t0.15 high clamp 4 (0.9.6)", r["workers"]["count"] == 4)
r = klo.norm_level_opts("mid", json.dumps({"models": {"agent": "ja"}, "logic": "longlive"})) if False else klo.norm_level_opts("mid", '{"models":{"agent":"ja"},"logic":"longlive"}')
check("t0.19 json-string input", r["models"]["agent"] == "ja" and r["logic"] == "longlive")

print("\nИТОГО: %d/%d PASS, %d FAIL" % (len(PASS), len(PASS) + len(FAIL), len(FAIL)))
sys.exit(0 if not FAIL else 1)

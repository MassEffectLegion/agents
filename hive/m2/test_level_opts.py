# -*- coding: utf-8 -*-
"""test_level_opts.py — быстрые проверки norm_level_opts (t0-серия 079a96cf)."""
import importlib.util, os, sys, json

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("kg_level_opts",
                                              os.path.join(HERE, "kg_level_opts.py"))
m = importlib.util.module_from_spec(spec)
sys.modules["kg_level_opts"] = m
spec.loader.exec_module(m)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (("  " + detail) if detail else ""))


# t0.1 legacy
check("t0.1 None -> {}", m.norm_level_opts("basic", None) == {})
check("t0.2 '' -> {}", m.norm_level_opts("basic", "") == {})
check("t0.3 '{}' -> {}", m.norm_level_opts("basic", "{}") == {})
check("t0.4 {} -> {}", m.norm_level_opts("basic", {}) == {})
# t0.5 flat M2 compat
r = m.norm_level_opts("basic", {"model_a": "gpt-x"})
check("t0.5 flat model_a -> models.agent", r.get("models", {}).get("agent") == "gpt-x", str(r))
# t0.6 nested full mid
r = m.norm_level_opts("mid", {
    "models": {"agent": "m1", "agent_b": "m2", "coordinator": "m3", "worker": "m4"},
    "workdirs": ["E:/a", "E:/b"],
    "workers": {"enabled": True, "count": 2, "mode": "parallel"},
    "role": "executor", "logic": "longlive", "prompts_yaml": "mid.agent.yaml"})
check("t0.6 agent", r["models"]["agent"] == "m1")
check("t0.7 agent_b", r["models"]["agent_b"] == "m2")
check("t0.8 workdirs", r["workdirs"] == ["E:/a", "E:/b"])
check("t0.9 workers on 2", r["workers"] == {"enabled": True, "count": 2, "mode": "parallel"})
check("t0.10 role executor", r["role"] == "executor")
check("t0.11 logic longlive", r["logic"] == "longlive")
check("t0.12 prompts_yaml", r["prompts_yaml"] == "mid.agent.yaml")
# t0.13 basic workers 0/2/4 (0.9.5 HR 1ffb7aa0)
r = m.norm_level_opts("basic", {"models": {"agent": "m1"}, "workers": {"enabled": True, "count": 4}})
check("t0.13 basic clamp 2 (0.9.6)", r["workers"]["enabled"] is True and r["workers"]["count"] == 2)
# t0.14 mid count clamp
r = m.norm_level_opts("mid", {"models": {"agent": "m1"}, "workers": {"enabled": True, "count": 9}})
check("t0.14 mid clamp 4 (0.9.5)", r["workers"]["count"] == 4)
# t0.15 high clamp 4
r = m.norm_level_opts("high", {"workers": {"enabled": True, "count": 9}})
check("t0.15 high clamp 4", r["workers"]["count"] == 4)
# t0.16 bad values
r = m.norm_level_opts("high", {"logic": "hacker", "role": "root", "workers": {"mode": "warp"}})
check("t0.16 bad logic -> longlive (0.9.5)", r["logic"] == "longlive")
check("t0.17 bad role -> None", r["role"] is None)
check("t0.18 bad mode -> parallel", r["workers"]["mode"] == "parallel")
# t0.19 json string input
r = m.norm_level_opts("mid", json.dumps({"models": {"agent": "ja"}, "logic": "longlive"}))
check("t0.19 json-string input", r["models"]["agent"] == "ja" and r["logic"] == "longlive")
# t0.20 garbage
check("t0.20 garbage -> {}", m.norm_level_opts("mid", "not-json{{") == {})

print("\nИТОГО: %d/%d PASS, %d FAIL" % (len(PASS), len(PASS) + len(FAIL), len(FAIL)))
sys.exit(0 if not FAIL else 1)

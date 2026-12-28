# -*- coding: utf-8 -*-
"""v0.5.3 (HTQ fc3aa491, key_gemma): нормализация моделей + логика работы агентов.

Тест падал на коде 0.5.2 (там /v1/models = list[dict] уходил в set()/sorted()/
ключ dict -> TypeError "cannot use 'dict' as a dict key", а UI получал
[object Object] вместо имён моделей)."""
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import api_core as AC          # noqa: E402
import kg_settings as KS       # noqa: E402

PASS = [0]
FAIL = [0]


def chk(name, cond):
    if cond:
        PASS[0] += 1
        print("  PASS " + name)
    else:
        FAIL[0] += 1
        print("  FAIL " + name)


RAW = [{"id": "qwen3.8-27b-df", "object": "model"}, {"id": "kimi-k2"},
       {"name": "glm-4.6"}, {"model": "gpt-4o"}, "qwen3.8-flash-df",
       {"id": "qwen3.8-27b-df"}, None, "", {"other": 1}]

names = AC.normalize_models(RAW)
chk("normalize_models -> list[str]", all(isinstance(x, str) for x in names))
chk("ids/names/models extracted",
    names == ["qwen3.8-27b-df", "kimi-k2", "glm-4.6", "gpt-4o", "qwen3.8-flash-df"])
chk("dedupe", names.count("qwen3.8-27b-df") == 1)
chk("garbage dropped", "" not in names and None not in names)
chk("empty-safe", AC.normalize_models(None) == [])

wd = tempfile.mkdtemp()
cfgp = os.path.join(wd, "config.json")
io.open(cfgp, "w", encoding="utf-8").write(json.dumps({
    "api_url": "https://aihive.invalid/v1", "token": "t",
    "modes": {"active": "medium",
              "slots": {"mid": {"agent_1": {"id": "qwen3.8-27b-df"},
                                "agent_2": "kimi-k2"}}}}))

svc = KS.SettingsService(cfgp, available_models=RAW, core_tools=[], pending_tools=[])
chk("__init__ normalized", svc.available_models == names)
v = svc.get_view()
chk("view.models.available list[str]",
    all(isinstance(x, str) for x in v["models"]["available"]))
mp = v["modes"]
chk("dict-слот не роняет modes_view", not mp.get("plan_error"))
# v0.5.3 (rest#157): по семантике s5 (ЗА ? человека, HR b98c39cf Q1)
# режим mid = ОДИН агент + вторая модель проверки качества,
# то есть plan.agents должен быть из ОДНОЙ модели, а вторая — в quality_model.
plan = (mp.get("plan") or {})
chk("dict-слот нормализован в plan.agents",
    plan.get("agents", []) == ["qwen3.8-27b-df"])
chk("вторая модель нормализована в plan.quality_model",
    plan.get("quality_model") == "kimi-k2")

try:
    svc.set_model("chat_model", "qwen3.8-27b-df")
    chk("известная модель принята", True)
except Exception as ex:  # noqa: BLE001
    chk("известная модель принята (%s)" % ex, False)
try:
    svc.set_model("chat_model", "model-net-sushchestvuet")
    chk("неизвестная модель отвергнута", False)
except KS.SettingsError:
    chk("неизвестная модель отвергнута", True)

# ---- логика работы агентов (ТЗ: serial 1 задача vs peer-2-peer 3 задачи) ----
s2 = KS.SettingsService(cfgp, available_models=["a", "b"], core_tools=[])
ov = s2.get_view()["modes"]["orchestration"]
chk("orchestration в view", isinstance(ov, dict) and len(ov["options"]) == 2)
chk("по умолчанию serial/1", ov["mode"] == "serial" and ov["parallel_tasks"] == 1)
chk("лимит peer2peer = 9", ov["options"][1]["max_tasks"] == 9)
chk("алиас p2p", s2.set_orchestration("p2p")["orchestration"] == "peer2peer")
chk("явный выбор режима даёт максимум", s2.set_orchestration("peer2peer")["parallel_tasks"] == 9)
chk("serial + остаток 3 -> 1 (не ломает «Применить»)",
    s2.set_orchestration("serial", 3)["parallel_tasks"] == 1)
chk("peer2peer + 12 -> 9 (clamp по режиму)",
    s2.set_orchestration("peer2peer", 12)["parallel_tasks"] == 9)
try:
    s2.set_orchestration("peer2peer", 0)
    chk("parallel_tasks < 1 отвергнут", False)
except KS.SettingsError:
    chk("parallel_tasks < 1 отвергнут", True)
try:
    s2.set_orchestration("peer2peer", "abc")
    chk("не-число отвергнуто", False)
except KS.SettingsError:
    chk("не-число отвергнуто", True)
try:
    s2.set_orchestration("roys")
    chk("левая логика отвергнута", False)
except KS.SettingsError:
    chk("левая логика отвергнута", True)
s3 = KS.SettingsService(cfgp, available_models=["a"], core_tools=[])
r3 = s3.apply_payload({"orchestration": {"mode": "peer2peer", "parallel_tasks": 2}})
chk("apply_payload: секция orchestration", "orchestration" in r3.get("changed", []))
chk("apply_payload: overrides записаны",
    s3.overrides.get("agent.orchestration") == "peer2peer"
    and s3.overrides.get("agent.parallel_tasks") == 2)

print("RESULT: PASS=%d FAIL=%d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)

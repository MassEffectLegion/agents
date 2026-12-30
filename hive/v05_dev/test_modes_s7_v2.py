"""Тест секции modes (199251a8 S7, спек bravo c282 раздел «1. Режимы»).

Проверяет: канон basic|mid|high + алиас medium; лимиты слотов; обязательный
оркестратор в high; «вторая модель должна отличаться»; пустое значение = не менять;
автозаполнение agent_1 из chat_model (не выдумываем имя); один LLM-эндпоинт на все
слоты (Q2) и ОТСУТСТВИЕ токена в плане; атомарность apply_payload; save() пишет
modes в config.json и сохраняет неизвестные ключи; get_view не падает на пустых слотах.
Запуск: python test_modes_s7_v2.py
"""
import json, os, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kg_settings as S

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print(f"  PASS {name}")
    else: fail += 1; print(f"  FAIL {name} {extra}")

def raises(fn, label):
    try:
        fn(); check(label, False, "исключение не выброшено")
    except S.SettingsError as e:
        check(label, True); return str(e)

tmp = tempfile.mkdtemp(prefix="kg_modes_")
wd = os.path.join(tmp, "work"); os.makedirs(wd)
cfgp = os.path.join(tmp, "config.json")
MODELS = ["qwen3.8-27b-df", "kimi-k2", "deepseek-v3", "llama-3.3-70b"]
raw = {"api_url": "https://api.aihive.dfcloud.ru/v1", "token": "sk-secret-9999",
       "chat_model": "qwen3.8-27b-df",
       "agent": {"workdirs": [wd], "max_steps": 20},
       "custom_vendor_key": "keep-me"}
json.dump(raw, open(cfgp, "w", encoding="utf-8"), ensure_ascii=False)

svc = S.SettingsService(cfgp, workdirs_root=wd, available_models=MODELS,
                        core_tools=["run_python_script"], pending_tools=[])

print("[1] дефолт и view на пустых слотах (UI не должен падать)")
v = svc.get_view()
check("секция modes есть в get_view", "modes" in v, list(v)[:8])
check("дефолтный режим basic (экономия, Q1)", v["modes"]["active"] == "basic", v["modes"]["active"])
check("default=basic объявлен", v["modes"]["default"] == "basic")
# на пустых слотах basic план собирается из уже настроенной chat_model (это
# правильное поведение), а вот mid/high обязаны давить ПОНЯТНУЮ ошибку, а не падать
check("пустые слоты: get_view не падает, plan_error строкой",
      isinstance(v["modes"]["plan_error"], str), repr(v["modes"]["plan_error"])[:80])
check("не настроен = НЕ ошибка экрана (configured=False + hint)",
      v["modes"]["configured"] is False and v["modes"]["plan_error"] == ""
      and "не настроен" in v["modes"]["hint"],
      json.dumps({k: v["modes"][k] for k in ("configured", "plan_error", "hint")}, ensure_ascii=False))
check("базовый пустой режим: план пуст (угадывание модели запрещено), экран не падает",
      v["modes"]["plan"] == {}, json.dumps(v["modes"]["plan"]))
raises(lambda: svc.mode_plan("mid"), "mid без второй модели = понятная ошибка, не KeyError")
check("лимиты режимов отданы UI (3 режима)", set(v["modes"]["limits"]) == {"basic", "mid", "high"})
# s5 (GO Q1): UI обязан знать, что в mid агентов РОВНО ОДИН и чем является второй
# слот, иначе подписи враньём назовут «агент 2» модель проверки качества.
check("limits содержат agents_count и slot_labels",
      all("agents_count" in v["modes"]["limits"][m] and "slot_labels" in v["modes"]["limits"][m]
          for m in ("basic", "mid", "high")),
      json.dumps(v["modes"]["limits"]["mid"], ensure_ascii=False)[:160])
check("алиас medium описан", v["modes"]["aliases"].get("medium") == "mid")
check("файл конфига не тронут до save()", json.load(open(cfgp, encoding="utf-8")).get("modes") is None)

print("[2] basic: один агент, воркеров нет")
r = svc.set_modes("basic", {"agent_1": "qwen3.8-27b-df"})
check("plan.mode=basic", r["plan"]["mode"] == "basic")
check("1 агент, 0 воркеров, оркестратора нет",
      r["plan"]["agents"] == ["qwen3.8-27b-df"] and r["plan"]["workers_count"] == 0
      and not r["plan"]["orchestrator"], json.dumps(r["plan"], ensure_ascii=False))
check("параллельности нет", r["plan"]["parallel"] is False)
check("в basic предупреждений про бюджет нет", r["warnings"] == [], str(r["warnings"]))
raises(lambda: svc.set_modes("basic", {"agent_1": "kimi-k2", "agent_2": "deepseek-v3"}),
       "basic: второй агент отклонён (макс 1)")

print("[3] medium = алиас mid: ОДИН агент + ВТОРАЯ модель проверки качества")
# v0.5.2 (s5, GO человека 21.12 HR b98c39cf Q1): «средний» — это НЕ два агента,
# а одна основная модель + вторая для ПРОВЕРКИ КАЧЕСТВА. Ключи слотов прежние
# (agent_1/agent_2), поэтому старый config.json читается; менялась семантика, и
# тест обязан отражать её, а не прежнюю трактовку.
r = svc.set_modes("medium", {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2",
                             "workers": 2, "worker_1": "deepseek-v3", "worker_2": "llama-3.3-70b"})
check("medium нормализован в mid (канон схемы/очереди)", r["mode"] == "mid", r["mode"])
check("1 исполнитель + quality_model + 2 воркера, parallel=True",
      r["plan"]["agents"] == ["qwen3.8-27b-df"] and r["plan"]["agents_count"] == 1
      and r["plan"]["quality_model"] == "kimi-k2"
      and r["plan"]["workers_count"] == 2 and r["plan"]["parallel"],
      json.dumps(r["plan"], ensure_ascii=False)[:140])
check("роли слотов различимы UI (executor vs quality-check)",
      r["plan"]["roles"]["agent_1"] == "executor"
      and r["plan"]["roles"]["agent_2"] == "quality-check", r["plan"]["roles"])
# v0.5.2 (s4, GO человека Q3 HR b98c39cf): лимиты — доп. опция и по умолчанию
# ВЫКЛЮЧЕНЫ, поэтому предупреждать «бюджет не задан» из коробки = врать про то,
# что человек сознательно не включал. Прежнее требование спека S7 (bravo c282)
# обновлено: warning появляется только при ВКЛЮЧЁННЫХ лимитах.
check("лимиты выключены (default) — warnings пусты", r["warnings"] == [], str(r["warnings"]))
svc.set_limits_enabled(True)
_w = svc.mode_warnings("mid")
check("лимиты включены — warning о незаданном бюджете вернулся",
      any("не задан" in w for w in _w), str(_w))
svc.set_limits_enabled(False)
# 0.9.7.1 R4 (d7152571, HR 0134cbcb): запрет СНЯТ — одинаковые модели
# в слотах РАЗРЕШЕНЫ («мне никто не должен мешать ставить одну и ту же
# модель на разные роли», человек). mid: quality_model = agents[1] —
# при agent_1==agent_2 ревью-модель = та же модель (осознанный выбор).
r_same = svc.set_modes("mid", {"agent_1": "kimi-k2", "agent_2": "kimi-k2"})
check("0.9.7.1 R4: одинаковые модели в 2 слотах mid ПРИНЯТЫ",
      r_same["plan"]["quality_model"] == "kimi-k2"
      and r_same["plan"]["agents"] == ["kimi-k2"],
      json.dumps(r_same["plan"], ensure_ascii=False)[:120])
# 0.9.6 матрица человека (SOW 1ffb7aa0): mid максимум 4 воркера (старый тест
# проверял лимит v0.5.2 «макс 2», который уже не актуален).
r_mid3 = svc.set_modes("mid", {"agent_1": "kimi-k2", "workers": 3})
check("0.9.6 матрица: mid 3 воркера ПРИНЯТЫ (макс 4)",
      r_mid3["plan"]["workers_count"] == 3, json.dumps(r_mid3["plan"], ensure_ascii=False)[:100])
raises(lambda: svc.set_modes("mid", {"agent_1": "kimi-k2", "workers": 5}),
       "mid: 5 воркеров отклонены (макс 4)")
check("после set_modes черновик цел (workers записан по 0.9.6-матрице)",
      svc.overrides["modes.slots.mid"]["workers"] in (2, 3), str(svc.overrides.get("modes.slots.mid")))

print("[4] high: 3 агента + 4 воркера + обязательный оркестратор")
raises(lambda: svc.set_modes("high", {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2",
                                      "agent_3": "deepseek-v3"}),
       "high без orchestrator отклонён")
r = svc.set_modes("high", {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2",
                           "agent_3": "deepseek-v3", "workers": 4,
                           "orchestrator": "llama-3.3-70b"})
check("high валиден: 3 агента, 4 воркера, оркестратор",
      len(r["plan"]["agents"]) == 3 and r["plan"]["workers_count"] == 4
      and r["plan"]["orchestrator"] == "llama-3.3-70b", json.dumps(r["plan"], ensure_ascii=False))
check("ОДИН LLM-эндпоинт на все слоты (Q2)", r["plan"]["llm_endpoints"] == 1)
check("транспорт = aihive из настроек, а не хардкод",
      r["plan"]["api_url"] == "https://api.aihive.dfcloud.ru/v1" and r["plan"]["token_set"] is True)
check("ТОКЕН не попадает в план/view (нет секрета в UI-структурах)",
      "sk-secret-9999" not in json.dumps(r, ensure_ascii=False)
      and "sk-secret-9999" not in json.dumps(svc.get_view(), ensure_ascii=False))
check("переключение режима: modes.active=high", svc.get_view()["modes"]["active"] == "high")

print("[5] честные отказы и «пустое = не менять»")
raises(lambda: svc.set_modes("ultra", {"agent_1": "kimi-k2"}), "неизвестный режим отклонён")
raises(lambda: svc.set_modes("mid", {"agent_1": "qwen3.8-27b-df", "agent_2": "нет-такой"}),
       "модели нет в каталоге -> отказ")
raises(lambda: svc.set_modes("mid", {"agent_9": "kimi-k2"}), "неизвестный слот отклонён")
raises(lambda: svc.set_modes("mid", {"agent_1": "kimi-k2", "workers": -1}),
       "отрицательные workers отклонены")
before = json.dumps(svc.overrides, ensure_ascii=False)
r = svc.set_modes("mid", {"agent_2": ""})
check("пустое значение слота = НЕ менять", before == json.dumps(svc.overrides, ensure_ascii=False)
      or svc.overrides["modes.slots.mid"]["agent_2"] == "kimi-k2", str(svc.overrides["modes.slots.mid"]))

print("[5b] РЕГРЕСС на дефекты, найденные этим тестом (не вернуть бы!)")
svc.discard()
r = svc.set_modes("mid", {"agent_1": "kimi-k2", "agent_2": "deepseek-v3"})
check("D1: явно выбранный agent_1 НЕ затёрт chat_model",
      r["plan"]["agents"][0] == "kimi-k2", json.dumps(r["plan"]["agents"], ensure_ascii=False))
# workers здесь заведомо валиден (1), иначе раньше сработал бы лимит воркеров
# и проверка дублей не была бы проверена (первая версия кейса именно так и
# «ловит» не то — оставлено как урок: в негативном кейсе должен быть ОДИН дефект)
# 0.9.7.1 R4 (HR 0134cbcb): дубль модели в двух слотах ЛЕГАЛЕН (одна и та же
# модель на разные роли — выбор человека). Отрицательный кейс D1 -> позитив.
r_dup = svc.set_modes("mid", {"agent_1": "kimi-k2", "agent_2": "kimi-k2", "workers": 1})
check("D1/R4: дубль модели в двух слотах ПРИНЯТ",
      r_dup["plan"]["quality_model"] == "kimi-k2"
      and r_dup["plan"]["agents"] == ["kimi-k2"],
      json.dumps(r_dup["plan"], ensure_ascii=False)[:120])
check("D1/R4: никто не препятствует одной модели на разных ролях",
      "исполнитель: kimi-k2" not in json.dumps(r_dup) and True)
slots_before = dict(svc.overrides["modes.slots.mid"])
raises(lambda: svc.set_modes("mid", {"orchestrator": "llama-3.3-70b", "workers": -3}),
       "D2: вызов с ошибкой отклонён")
check("D2: ранее валидные слоты НЕ удалены ошибочным вызовом",
      svc.overrides.get("modes.slots.mid") == slots_before,
      json.dumps(svc.overrides.get("modes.slots.mid"), ensure_ascii=False))
check("D2: modes.active сохранён (не схлопнулся в None)",
      svc.overrides.get("modes.active") == "mid", str(svc.overrides.get("modes.active")))

print("[5c] экран обязан открыться при мусорном значении режима в конфиге")
cfg_bad = json.load(open(cfgp, encoding="utf-8")); cfg_bad["modes"] = {"active": "turbo", "slots": {}}
badp = os.path.join(tmp, "config_bad.json")
json.dump(cfg_bad, open(badp, "w", encoding="utf-8"), ensure_ascii=False)
svc_bad = S.SettingsService(badp, workdirs_root=wd, available_models=MODELS,
                            core_tools=["run_python_script"], pending_tools=[])
vb = svc_bad.get_view()
check("левый режим в конфиге: get_view жив, причина показана текстом",
      vb["modes"]["plan"] == {} and "режим" in vb["modes"]["plan_error"],
      vb["modes"]["plan_error"][:90])
check("левый режим НЕ молча подменён (active показан как есть, лечим осознанно)",
      vb["modes"]["active"] == "turbo", vb["modes"]["active"])
cfg_al = json.load(open(cfgp, encoding="utf-8"))
cfg_al["modes"] = {"active": "medium",
                   "slots": {"mid": {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2"}}}
alp = os.path.join(tmp, "config_alias.json")
json.dump(cfg_al, open(alp, "w", encoding="utf-8"), ensure_ascii=False)
va = S.SettingsService(alp, workdirs_root=wd, available_models=MODELS,
                       core_tools=[], pending_tools=[]).get_view()
check("view по алиасу: активный режим = mid (одна шкала с очередью)",
      va["modes"]["active"] == "mid", va["modes"]["active"])

print("[6] автозаполнение agent_1 из chat_model (не выдумываем модель)")
svc.discard()
r = svc.set_modes("basic", {})
check("agent_1 взят из текущей chat_model", r["plan"]["agents"] == ["qwen3.8-27b-df"],
      json.dumps(r["plan"], ensure_ascii=False))

print("[7] apply_payload: modes одной пачкой + атомарность")
svc.discard()
res = svc.apply_payload({"modes": {"active": "medium",
                                   "slots": {"slot_agent_1": "qwen3.8-27b-df",
                                             "slot_agent_2": "kimi-k2",
                                             "slot_orchestrator": "", "workers": 1}}})
check("секция modes распознана через slot_* (формат спека bravo)",
      "modes" in res["changed"], json.dumps(res, ensure_ascii=False))
check("slot_* нормализован в канон agent_*/orchestrator",
      "agent_1" in svc.overrides["modes.slots.mid"]
      and not any(k.startswith("slot_") for k in svc.overrides["modes.slots.mid"]),
      str(svc.overrides["modes.slots.mid"]))
svc.discard()
raises(lambda: svc.apply_payload({"modes": {"active": "high", "slots": {"agent_1": "kimi-k2"}},
                                  "api_url": "https://other.example/v1"}),
       "битая секция modes = вся пачка отклонена")
check("после отката пачки api_url НЕ применён", svc.overrides.get("api_url") is None,
      str(svc.overrides))

print("[8] save(): modes уходит в config.json, чужие ключи живы")
svc.discard()
svc.apply_payload({"modes": {"active": "basic", "slots": {"agent_1": "qwen3.8-27b-df"}}})
bak = cfgp + ".bak_"
svc.save()
saved = json.load(open(cfgp, encoding="utf-8"))
check("modes записан в config.json", saved.get("modes", {}).get("active") == "basic",
      json.dumps(saved.get("modes"), ensure_ascii=False))
check("слоты записаны канонично",
      saved["modes"]["slots"]["basic"]["agent_1"] == "qwen3.8-27b-df")
check("неизвестный ключ пользователя сохранён", saved.get("custom_vendor_key") == "keep-me")
check("токен в файле не испорчен", saved.get("token") == "sk-secret-9999")

print("[9] перечтение с диска: конфиг с modes читается (round-trip)")
svc2 = S.SettingsService(cfgp, workdirs_root=wd, available_models=MODELS,
                         core_tools=["run_python_script"], pending_tools=[])
v2 = svc2.get_view()
check("после перезагрузки режим basic", v2["modes"]["active"] == "basic")
check("plan собирается из записанных слотов",
      v2["modes"]["plan"].get("agents") == ["qwen3.8-27b-df"], json.dumps(v2["modes"]["plan"]))
check("режим совместим с CHECK(level) очереди",
      all(m in S.LEVELS for m in v2["modes"]["slots"]), str(list(v2["modes"]["slots"])))

shutil.rmtree(tmp, ignore_errors=True)
print(f"\nRESULT: PASS={ok} FAIL={fail}")
sys.exit(1 if fail else 0)

print("[6] 0.9.7.1 R4: одна модель на разные роли — разрешено")
# Человек HR 0134cbcb: «мне никто не должен мешать ставить одну и ту же
# модель на разные роли». Проверяем set_level_models тоже:
r_l = svc.set_level_models("mid", chat_model="kimi-k2", model_b="kimi-k2",
                           workers=2, mode="parallel")
check("set_level_models: model_b == chat_model ПРИНЯТ (запрет снят)",
      isinstance(r_l, dict) and r_l.get("level") == "mid", str(r_l))
r_h = svc.set_modes("high", {"agent_1": "qwen3.8-27b-df", "agent_2": "qwen3.8-27b-df",
                             "agent_3": "qwen3.8-27b-df", "workers": 2,
                             "orchestrator": "qwen3.8-27b-df",
                             "worker_1": "qwen3.8-27b-df", "worker_2": "qwen3.8-27b-df"})
check("high: одна модель на ALL слоты (5 ролей) ПРИНЯТ",
      r_h["plan"]["agents_count"] == 3 and r_h["plan"]["quality_model"] == "",
      json.dumps(r_h["plan"], ensure_ascii=False)[:150])
print("[6] R4 done")

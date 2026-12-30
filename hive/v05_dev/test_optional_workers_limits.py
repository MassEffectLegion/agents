# -*- coding: utf-8 -*-
"""test_optional_workers_limits.py — воркеры как ОПЦИЯ + лимиты как доп. опция +
метки [vision]/[не для агента] (v0.5.2, задача 1f2e9eab, шаг s4;
GO человека 21.12, HR b98c39cf Q1(B/C) и Q3).

Смысл GO:
  Q1 B/C: «опциональное использование двух воркеров как саб-агентов»; в слотах
    режимов голые имена моделей — нужны метки [vision]/[не для агента] (на
    вкладке «Агент» метки есть, в режимах — нет);
  Q3: «лимиты и ограничения нужны будут позже… отметка стоит — работают,
    нет — не работают; на данной версии ПО по умолчанию лимитов нет».

Проверяем поведение, а не наличие кнопок: выключенные воркеры НЕ участвуют в
плане и НЕ включают parallel; включённые — как раньше; лимиты по умолчанию
выключены (в старом конфиге ключа нет), предупреждение «бюджет не задан» при
выключенных лимитах — ложь и его быть не должно; метки моделей считает бэкэнд.

Запуск: python v05_dev/test_optional_workers_limits.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0. На HEAD без s4 краснеет (git archive — обязательно).
"""
import io
import json
import os
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "v05_dev"))

import tempfile  # noqa: E402

PASS, FAIL = [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" | " + str(extra)[:130]) if extra else ""))


def main():
    print("== test_optional_workers_limits: repo=%s" % REPO)
    import kg_settings as S

    tmp = tempfile.mkdtemp(prefix="kg_s4opt_")
    wd = os.path.join(tmp, "work"); os.makedirs(wd)
    cfgp = os.path.join(tmp, "config.json")
    MODELS = ["qwen3.8-27b-df", "kimi-k2", "deepseek-v3", "llama-3.3-70b",
              "bge-m3", "qwen-vl-max"]
    json.dump({"api_url": "https://api.aihive.dfcloud.ru/v1", "token": "sk-x",
               "chat_model": "qwen3.8-27b-df",
               "agent": {"workdirs": [wd], "max_cost_rub": 50}},
              io.open(cfgp, "w", encoding="utf-8"), ensure_ascii=False)
    svc = S.SettingsService(cfgp, workdirs_root=wd, available_models=MODELS,
                            core_tools=[], pending_tools=[])

    print("[1] воркеры — опция (GO Q1)")
    slots = {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2",
             "workers": 2, "worker_1": "deepseek-v3", "worker_2": "llama-3.3-70b"}
    r = svc.set_modes("mid", dict(slots, workers_on=False))
    p = r["plan"]
    chk("workers_off_count_0", p["workers_count"] == 0, p["workers_count"])
    chk("workers_off_kept_as_configured", p["workers_configured"] == 2,
        p.get("workers_configured"))
    chk("workers_off_no_parallel", p["parallel"] is False)
    chk("workers_off_enabled_flag", p["workers_enabled"] is False)
    r = svc.set_modes("mid", dict(slots, workers_on=True))
    p = r["plan"]
    chk("workers_on_two_workers", p["workers_count"] == 2 and len(p["workers"]) == 2,
        json.dumps(p, ensure_ascii=False)[:110])
    chk("workers_on_parallel", p["parallel"] is True)
    chk("workers_on_roles_have_workers",
        p["roles"].get("worker_1") == "worker", p["roles"])
    # старые конфиги/вызовы без workers_on: семантика по числу (обратная совместимость)
    r = svc.set_modes("mid", dict(slots))
    chk("legacy_workers_count_implies_on", r["plan"]["workers_count"] == 2,
        r["plan"]["workers_count"])
    chk("legacy_workers_enabled_true", r["plan"]["workers_enabled"] is True)
    # выключенные воркеры не валят план битым именем (слоты — черновик UI)
    r = svc.set_modes("mid", dict(slots, worker_1="нет-такой", workers_on=False))
    chk("workers_off_skips_validation", r["plan"]["workers_count"] == 0)
    try:
        svc.set_modes("mid", dict(slots, worker_1="нет-такой", workers_on=True))
        chk("workers_on_validates_names", False, "битое имя принято")
    except S.SettingsError:
        chk("workers_on_validates_names", True)

    print("[2] лимиты — доп. опция, по умолчанию ВЫКЛ (GO Q3)")
    chk("limits_default_off", svc.limits_enabled() is False)
    v = svc.get_view()
    chk("view_has_limits_enabled", v["limits"].get("limits_enabled") is False,
        json.dumps(v["limits"], ensure_ascii=False)[:120])
    # предупреждение «бюджет не задан» при выключенных лимитах = ложь
    mid_slots = {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2"}
    r = svc.set_modes("mid", mid_slots)
    chk("no_budget_warning_when_limits_off",
        not any("max_cost_rub" in w for w in r["warnings"]), str(r["warnings"]))
    svc.set_limits(max_cost_rub=None)
    svc.set_limits_enabled(True)
    chk("limits_on_after_checkbox", svc.limits_enabled() is True)
    r = svc.set_modes("mid", mid_slots)
    # max_cost_rub в конфиге задан (50) — предупреждать про него было бы ложью;
    # про max_minutes (не задан) при ВКЛЮЧЁННЫХ лимитах предупреждение обязаны дать
    chk("limits_on_warns_about_unset_limit",
        any("не задан" in w for w in r["warnings"]), str(r["warnings"]))
    chk("limits_on_no_false_cost_warning",
        not any("max_cost_rub" in w for w in r["warnings"]), str(r["warnings"]))
    res = svc.apply_payload({"limits": {"limits_enabled": False, "max_steps": 30}})
    chk("payload_limits_enabled_off", "limits" in res["changed"]
        and svc.limits_enabled() is False, json.dumps(res, ensure_ascii=False)[:120])
    res = svc.apply_payload({"limits": {"limits_enabled": True}})
    chk("payload_limits_enabled_on", svc.limits_enabled() is True)

    print("[3] метки моделей [vision]/[не для агента] (GO Q1 B/C)")
    chk("tag_vision", svc.model_tags("qwen-vl-max") == ["vision"])
    chk("tag_embed_no_agent", svc.model_tags("bge-m3") == ["no_agent"],
        svc.model_tags("bge-m3"))
    chk("tag_plain_llm_empty", svc.model_tags("qwen3.8-27b-df") == [])
    v = svc.get_view()
    tags = (v.get("models") or {}).get("tags") or {}
    chk("view_model_tags_present", tags.get("bge-m3") == ["no_agent"]
        and tags.get("qwen-vl-max") == ["vision"], json.dumps(tags, ensure_ascii=False)[:130])

    print("[4] конфиг агента: limits_enabled (старые конфиги = выкл)")
    from hive_agent.config import AgentConfig
    d0 = AgentConfig.from_dict({})
    chk("legacy_limits_off", getattr(d0, "limits_enabled", None) is False,
        "нет поля или True — старая сборка включит лимиты молча")
    d1 = AgentConfig.from_dict({"agent": {"limits_enabled": True}})
    chk("limits_on_from_config", d1.limits_enabled is True)

    print("[5] UI: чекбоксы и подписи (агрегация по исходнику)")
    html = io.open(os.path.join(REPO, "ui", "index.html"), encoding="utf-8").read()
    js = io.open(os.path.join(REPO, "ui", "agent.js"), encoding="utf-8").read()
    # 0.9.0 (70278415): глобальный set-workers-on удалён HR 1fe4d90e (R3, S7-секция 0.8.1);
    # актуальная реализация GO Q1 'воркеры — опция' = per-level чекбокс #agent-workers (mode-блок)
    chk("html_workers_on_checkbox", 'id="agent-workers"' in html)
    chk("html_limits_on_checkbox", 'id="set-limits-on"' in html)
    chk("html_mid_label_fixed", "2 агента + 2 воркера" not in html,
        "подписка mid обязана отражать GO Q1 (1 агент + 2 модели)")
    # 0.9.0: воркеры = level_opts.workers.enabled (collectModeOpts per-level); глобального тумблера нет
    chk("js_payload_workers_on", "workers.enabled" in js)
    chk("js_payload_limits_enabled", "limits_enabled" in js)
    chk("js_renders_model_tags", "model_tags" in js or "tags[" in js)

    print("== test_optional_workers_limits: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())

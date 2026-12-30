# -*- coding: utf-8 -*-
"""test_mid_dual_model_yaml.py — «средний» = ОДИН агент + ДВЕ модели + YAML-промты
(v0.5.2, задача 1f2e9eab, шаг s5; GO человека 21.12, HR b98c39cf, ответы Q1/Q4).

Что именно проверяем (не «функция существует», а смысл GO):
  1. mid перестаёт быть «двумя агентами»: plan.agents = ОДИН исполнитель,
     вторая модель уходит в quality_model (проверка качества) — прежние ключи
     слотов agent_1/agent_2 сохранены, старые config.json читаются;
  2. системных промтов БОЛЬШЕ ОДНОГО и они из YAML уровня exe (файлы в бандле,
     правка без правки кода); нет файла — встроенный fallback = прежний
     SYSTEM_PROMPT (сборка не меняет поведение молча);
  3. вторая модель реально СПРАШИВАЕТСЯ до финального ответа (живой прогон с
     фейковым API: OK/FIX, расход в общей копилке, сбой сети ≠ провал задачи);
  4. обратная совместимость: basic/high без quality_model; старые конфиги =
     basic/agent (прежнее поведение).

Запуск: python v05_dev/test_mid_dual_model_yaml.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0, rc=0. На HEAD без шага s5 краснеет (иначе тест
ничего не доказывает — проверка через git archive HEAD).
"""
import io
import json
import os
import queue
import sys
import threading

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


class Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        return self

    def json(self):
        return self._p


class FakeApi:
    """Очередь ответов; 'raise' в списке кидает (эмуляция сетевой ошибки)."""
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def post(self, path, json=None, timeout=None):
        self.calls.append((path, json))
        r = self.replies.pop(0) if self.replies else {"choices": [{}]}
        if r == "raise":
            raise RuntimeError("network down")
        return Resp(r)


class DummyStore:
    """append_usage бросает: проверка качества не должна ронять цикл из-за БД."""
    def append_usage(self, *a, **k):
        raise RuntimeError("db locked")


def llm_reply(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def main():
    print("== test_mid_dual_model_yaml: repo=%s" % REPO)

    # ---------- 1. YAML-промты (файлы уровня exe) ----------
    print("[1] файлы промтов и мини-YAML")
    pdir = os.path.join(REPO, "v05_dev", "prompts")
    chk("prompts_dir_exists", os.path.isdir(pdir))
    need = ["basic.agent.yaml", "mid.agent.yaml", "mid.reviewer.yaml",
            "high.agent.yaml", "high.coordinator.yaml", "high.reviewer.yaml",
            "user_task_template.yaml"]
    for fn in need:
        chk("prompt_file:" + fn, os.path.isfile(os.path.join(pdir, fn)))

    try:
        import kg_prompts as KP
        chk("kg_prompts_imports", True)
    except Exception as e:  # noqa: BLE001
        chk("kg_prompts_imports", False, "%s: %s" % (type(e).__name__, e))
        print("== test_mid_dual_model_yaml: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
        return 1

    doc = KP.parse_simple_yaml(io.open(os.path.join(pdir, "mid.agent.yaml"),
                                       encoding="utf-8").read())
    chk("yaml_scalar_id", doc.get("id") == "mid.agent", doc.get("id"))
    chk("yaml_block_scalar", "hive" in (doc.get("prompt") or ""),
        repr(doc.get("prompt"))[:80])
    chk("yaml_no_leading_dash", not (doc.get("prompt") or "").startswith("- "),
        "block scalar не должен терять отступ")

    d, docs = KP.load_docs()
    chk("load_docs_from_repo", d and len(docs) >= 6, str(d))
    r = KP.resolve("mid", "agent", docs=docs)
    chk("resolve_mid_agent_yaml", r["source"] == "yaml" and r["id"] == "mid.agent", r["id"])
    chk("mid_prompt_says_second_model", "вторая модель" in r["prompt"].lower(),
        r["prompt"][:80])
    chk("alias_medium_same", KP.resolve("medium", "agent", docs=docs)["id"] == "mid.agent")
    rr = KP.resolve("mid", "reviewer", docs=docs)
    chk("mid_reviewer_yaml", rr["source"] == "yaml" and "OK" in rr["prompt"]
        and "FIX" in rr["prompt"], rr["id"])
    rw = KP.resolve("basic", "worker", docs=docs)
    chk("role_fallback_to_agent", rw["id"] == "basic.agent", rw["id"])
    rk = KP.resolve("чушь", "agent", docs=docs)
    chk("unknown_mode_falls_basic", rk["id"] in ("basic.agent", KP.FALLBACK_ID), rk["id"])
    fb = KP.resolve("mid", "agent", docs={})
    chk("empty_docs_builtin_fallback_nonempty",
        fb["source"] == "builtin" and fb["prompt"] == KP.FALLBACK_PROMPT
        and len(fb["prompt"]) > 100, fb["source"])
    chk("fallback_equals_old_system_prompt",
        "агент внутри клиента" in KP.FALLBACK_PROMPT)

    txt = KP.render_user_task({"title": "Собрати отчёт", "level": "mid",
                               "context": "клиент X", "artifact": "otchet.md",
                               "limits": "read-only", "deadline": "пт"},
                              docs=docs)
    chk("user_task_filled", "Собрати отчёт" in txt and "otchet.md" in txt, txt[:80])
    t2 = KP.render_user_task({"title": "T"}, docs=docs)
    chk("user_task_unknown_token_kept", "{context}" in t2, t2[:90])

    # ---------- 2. настройки: mid = 1 агент + quality_model ----------
    print("[2] kg_settings: семантика mid (GO Q1)")
    import kg_settings as S
    tmp = tempfile.mkdtemp(prefix="kg_s5_")
    wd = os.path.join(tmp, "work"); os.makedirs(wd)
    cfgp = os.path.join(tmp, "config.json")
    MODELS = ["qwen3.8-27b-df", "kimi-k2", "deepseek-v3", "llama-3.3-70b"]
    json.dump({"api_url": "https://api.aihive.dfcloud.ru/v1", "token": "sk-x",
               "chat_model": "qwen3.8-27b-df", "agent": {"workdirs": [wd]}},
              io.open(cfgp, "w", encoding="utf-8"), ensure_ascii=False)
    svc = S.SettingsService(cfgp, workdirs_root=wd, available_models=MODELS,
                            core_tools=[], pending_tools=[])
    chk("agent_count_mid_is_1", S.MODE_AGENT_COUNT["mid"] == 1, S.MODE_AGENT_COUNT)
    chk("agent_count_high_is_3", S.MODE_AGENT_COUNT["high"] == 3)
    r = svc.set_modes("mid", {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2"})
    plan = r["plan"]
    chk("mid_one_executor", plan["agents"] == ["qwen3.8-27b-df"], plan["agents"])
    chk("mid_agents_count_1", plan.get("agents_count") == 1)
    chk("mid_quality_model_second", plan.get("quality_model") == "kimi-k2",
        json.dumps(plan, ensure_ascii=False)[:120])
    chk("mid_roles_marked", plan["roles"].get("agent_1") == "executor"
        and plan["roles"].get("agent_2") == "quality-check", plan.get("roles"))
    chk("mid_workers_still_optional", plan["workers_count"] == 0)
    v = svc.get_view()
    lim_mid = v["modes"]["limits"]["mid"]
    chk("limits_expose_agents_count", lim_mid.get("agents_count") == 1, lim_mid)
    chk("slot_labels_semantics",
        "основная" in lim_mid["slot_labels"].get("agent_1", "")
        and "проверка качества" in lim_mid["slot_labels"].get("agent_2", ""),
        lim_mid.get("slot_labels"))
    # high не поехал: 3 исполнителя, quality_model не заполняется
    rh = svc.set_modes("high", {"agent_1": "qwen3.8-27b-df", "agent_2": "kimi-k2",
                                "agent_3": "deepseek-v3", "orchestrator": "llama-3.3-70b"})
    chk("high_still_three_executors", len(rh["plan"]["agents"]) == 3, rh["plan"]["agents"])
    chk("high_quality_model_empty", rh["plan"].get("quality_model") == "",
        rh["plan"].get("quality_model"))
    chk("high_coordinator_role", rh["plan"]["roles"].get("orchestrator") == "coordinator")
    try:
        svc.set_modes("mid", {"agent_1": "kimi-k2", "agent_2": "kimi-k2"})
        chk("mid_dup_still_rejected", False, "дубль не отклонён")
    except S.SettingsError:
        chk("mid_dup_still_rejected", True)
    rb = svc.set_modes("basic", {"agent_1": "qwen3.8-27b-df"})
    chk("basic_no_quality", rb["plan"]["quality_model"] == ""
        and rb["plan"]["agents"] == ["qwen3.8-27b-df"])

    # ---------- 3. AgentConfig: старые конфиги = прежнее поведение ----------
    print("[3] AgentConfig mode/role/quality_model")
    from hive_agent.config import AgentConfig
    d0 = AgentConfig.from_dict({})
    chk("legacy_default_basic", d0.mode == "basic" and d0.role == "agent"
        and d0.quality_model == "", (d0.mode, d0.role, d0.quality_model))
    d1 = AgentConfig.from_dict({"modes": {"active": "medium",
                                          "slots": {"mid": {"agent_1": "A", "agent_2": "B"}}}})
    chk("alias_to_mid_and_quality", d1.mode == "mid" and d1.quality_model == "B",
        (d1.mode, d1.quality_model))
    d2 = AgentConfig.from_dict({"modes": {"active": "high",
                                          "slots": {"high": {"agent_1": "A", "agent_2": "B",
                                                              "agent_3": "C",
                                                              "orchestrator": "D"}}}})
    chk("high_quality_empty", d2.mode == "high" and d2.quality_model == "")
    d3 = AgentConfig.from_dict({"modes": {"active": "mid", "slots": {"mid": {"agent_1": "A"}}}})
    chk("mid_without_second_model_empty", d3.quality_model == "", d3.quality_model)
    d4 = AgentConfig.from_dict({"agent": {"role": "COORDINATOR"}})
    chk("role_case_insensitive", d4.role == "coordinator", d4.role)
    d5 = AgentConfig.from_dict({"modes": {"active": "turbo"}, "agent": {"role": "хак"}})
    chk("garbage_falls_back", d5.mode == "basic" and d5.role == "agent", (d5.mode, d5.role))

    # ---------- 4. agent_loop: YAML-промт + живой quality-review ----------
    print("[4] agent_loop: промт по режиму и вторая модель (живой прогон)")
    from hive_agent.agent_loop import AgentLoop, SYSTEM_PROMPT
    src = io.open(os.path.join(REPO, "hive_agent", "agent_loop.py"),
                  encoding="utf-8").read()
    chk("loop_uses_system_prompt_method", "self._system_prompt()" in src)
    chk("loop_resets_quality_counter", "self._quality_passes = 0" in src,
        "поток переиспользуется: без сброса вторая задача «уже проверена»")
    chk("loop_quality_gate_before_done",
        0 < src.find("def _quality_review") < src.find('stop_reason="done"'),
        "проверка обязана стоять ДО закрытия сессии")

    def mkloop(mode="mid", qm="kimi-k2", api=None):
        cfg = AgentConfig.from_dict({})
        cfg.mode = mode; cfg.quality_model = qm
        cfg.workdirs = [wd]; cfg.rag_enabled = False
        return AgentLoop(cfg=cfg, api=api, store=DummyStore(),
                         events=queue.Queue(), stop=threading.Event())

    lp = mkloop()
    sp = lp._system_prompt()
    chk("system_prompt_from_yaml", "вторая модель" in sp.lower()
        and sp != SYSTEM_PROMPT, sp[:70])
    evs = []
    while not lp.events.empty():
        evs.append(lp.events.get())
    chk("system_prompt_event_emitted",
        any(e.get("type") == "system_prompt" and e.get("source") == "yaml" for e in evs),
        [e.get("type") for e in evs])
    lp_b = mkloop(mode="basic", qm="")
    # 0.9.1 (rest#1 27.12): ассерт "yaml != builtin" заменён контент-инвариантом —
    # basic.agent.yaml умышленно равен старому SYSTEM_PROMPT (обратная совместимость
    # s5: правка built-in промта меняла бы поведение молча, YAML-файл правится без
    # пересборки). _system_prompt_id не существует и никогда не существовало.
    try:
        import kg_prompts as KP
        _basic_doc = KP.resolve("basic", "agent")
        chk("basic_agent_yaml_content_equals_builtin",
            _basic_doc["source"] == "yaml" and _basic_doc["prompt"] == lp_b._system_prompt(),
            _basic_doc.get("source"))
    except Exception as e:  # noqa: BLE001
        chk("basic_agent_yaml_content_equals_builtin", False, "%s: %s" % (type(e).__name__, e))

    api_ok = FakeApi([llm_reply("OK: итог отвечает задаче")])
    lp2 = mkloop(api=api_ok)
    verdict = lp2._quality_review("s1", "готово, вот путь", "задача")
    chk("quality_ok_parsed", verdict and verdict["ok"] is True, verdict)
    chk("quality_used_second_model", api_ok.calls and
        api_ok.calls[0][1]["model"] == "kimi-k2",
        api_ok.calls[0][1]["model"] if api_ok.calls else None)
    chk("quality_request_has_no_tools", "tools" not in api_ok.calls[0][1],
        "ревьювер без инструментов — не может «починить» молча")
    chk("quality_usage_counted", lp2.usage_total.total >= 15, lp2.usage_total.total)
    api_fix = FakeApi([llm_reply("FIX: не указан путь к отчёту")])
    lp3 = mkloop(api=api_fix)
    v3 = lp3._quality_review("s1", "готово", "задача")
    chk("quality_fix_parsed", v3 and v3["ok"] is False and "путь" in v3["text"], v3)
    api_bad = FakeApi(["raise"])
    lp4 = mkloop(api=api_bad)
    chk("quality_network_error_degrades_to_none",
        lp4._quality_review("s1", "x", "y") is None)
    chk("basic_never_reviews", mkloop(mode="basic", qm="")._quality_review_enabled() is False)
    chk("mid_with_second_reviews", mkloop()._quality_review_enabled() is True)
    chk("mid_without_second_no_review",
        mkloop(qm="")._quality_review_enabled() is False)

    # ---------- 5. UI: слоты S7 удалены (0.9.0 HR e4cb84dd), peer-2-peer без кнопок ----------
    print("[5] ui/agent.js + index.html: легаси-разметки S7-слотов НЕТ, селект задачи жив")
    js = io.open(os.path.join(REPO, "ui", "agent.js"), encoding="utf-8").read()
    # 0.9.1 (rest#1 27.12): S7 «Матрица моделей» (slot_labels/labels["agent_N"]/
    # labels["orchestrator"]) удалена вместе с кнопками выбора логики — peer-2-peer
    # единственный формат. Инвариант вместо снятых ассертов: легаси-разметки нет,
    # а «Модель для задачи» (tk-level-model) — живой select в своей label.
    chk("js_no_legacy_logic_mode_buttons",
        "slot_labels" not in js and 'labels["agent_"]' not in js
        and 'labels["orchestrator"]' not in js
        and "Матрица моделей" not in js,
        "S7-слоты/кнопки выбора логики обязаны быть удалены (0.9.0 GO)")
    html = io.open(os.path.join(REPO, "ui", "index.html"), encoding="utf-8").read()
    # 0.9.4 (SOW HR 1ffb7aa0): поле «Модель для задачи (basic/mid; пусто = по
    # режиму)» УДАЛЕНО из формы задачи — модель агента задаётся в «Режиме
    # работы агента». Инвариант: селекта нет ни в html, ни в js.
    chk("tk_level_model_removed",
        'id="tk-level-model"' not in html and "tk-level-model" not in js
        and "perTaskModel" not in js,
        "0.9.4 SOW: «Модель для задачи» удалена (index.html + agent.js)")

    print("== test_mid_dual_model_yaml: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())

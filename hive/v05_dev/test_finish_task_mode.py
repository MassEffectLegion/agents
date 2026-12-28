# -*- coding: utf-8 -*-
"""test_finish_task_mode.py — режим «сделал → финализировал → цикл закончился»
(v0.5.2, задача 1f2e9eab, замечание F человека; эталон E:\\tmp\\hive\\devops_agent).

Что именно здесь дефект, а не косметика. Цикл hive и раньше останавливался, когда
модель ответила без tool_calls (agent_loop: stop_reason='done'). Значит «финализация»
происходила по ПЕРВОМУ УВЕРЕННОМУ «готово» — включая случай, когда обещанный отчёт
не создан: человек получал «задача выполнена» и пустую папку. Эталонный агент так не
мог: finish_task проверяет, что заявленные артефакты существуют и не пусты.

Поэтому проверяем три вещи, а не «функция существует»:
  1. КОНТРАКТ эталона (8 кейсов, включая «артефакт — файл 0 байт» и dict{artifact|file});
  2. инструмент ДОСТУПЕН модели (схема в tools.json) и хендлер привязан к имени
     (иначе та же история, что с вкладкой без initTabs: схема есть, вызов падает);
  3. ВЫБОР РЕЖИМА: по умолчанию longlive (прежнее поведение сохранено — иначе мы
     молча ломаем сборку, которую человек уже принял), once включается из config.json,
     неизвестное значение не роняет конфиг, а цикл обязан иметь путь остановки именно
     по финализации (stop_reason='finalized'), а не только по «модель замолчала».

Запуск: python v05_dev/test_finish_task_mode.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0, rc=0. На HEAD без шага s6 — краснеет (иначе тест ничего не
доказывает).
"""
import io
import json
import os
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

import tempfile  # noqa: E402

PASS, FAIL = [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" | " + str(extra)[:120]) if extra else ""))


def main():
    print("== test_finish_task_mode: repo=%s" % REPO)
    tool = os.path.join(REPO, "hive_agent", "tools", "finalize_tool.py")
    chk("finalize_tool_exists", os.path.isfile(tool))

    # ---------- 1. контракт эталона ----------
    ft = None
    try:
        from hive_agent.tools import finalize_tool as ft  # noqa: F401
        chk("finalize_tool_imports", True)
    except Exception as e:  # noqa: BLE001
        chk("finalize_tool_imports", False, "%s: %s" % (type(e).__name__, e))

    tmp = tempfile.mkdtemp(prefix="kg_fin_t_")
    good = os.path.join(tmp, "report.md")
    io.open(good, "w", encoding="utf-8").write("результат работы")
    empty = os.path.join(tmp, "empty.md")
    io.open(empty, "w", encoding="utf-8").write("")
    ctx = {"session_id": "s-test", "step": 7}

    def call(**args):
        return json.loads(ft.finish_task(ctx, args))

    if ft is not None:
        r = call(summary="")
        chk("reject_empty_summary", (not r["ok"]) and "summary cannot be empty" in r["error"], r)
        r = call(summary="   ")
        chk("reject_whitespace_summary", not r["ok"], r.get("error"))
        r = call(summary="готово")
        chk("accept_no_artifacts", r["ok"] is True, r)
        r = call(summary="готово", artifacts=[good])
        chk("accept_real_artifact", r["ok"] and r.get("finalized") is True
            and r.get("event") == "task_finished", r.get("event"))
        r = call(summary="готово", artifacts=[os.path.join(tmp, "nope.md")])
        chk("reject_missing_artifact", (not r["ok"]) and "nope.md" in r["error"]
            and r.get("missing"), r.get("missing"))
        r = call(summary="готово", artifacts=[empty])
        chk("reject_empty_file", (not r["ok"]) and r["error"].endswith("(empty)"), r.get("error"))
        r = call(summary="готово", artifacts=[{"artifact": good}])
        chk("dict_artifact_key_supported", r["ok"] is True, r.get("error"))
        r = call(summary="готово", artifacts=[{"file": good}])
        chk("dict_file_key_supported", r["ok"] is True, r.get("error"))
        r = call(summary="готово", artifacts=[{"path": good}, {"file": empty}])
        chk("mixed_good_and_empty_rejects", (not r["ok"]) and "empty.md" in r["error"], r)
        r = call(summary="готово", artifacts="не список")
        chk("reject_non_list_artifacts", not r["ok"], r.get("error"))
        r = call(summary="x" * 2000, artifacts=[good])
        chk("long_summary_ok", r["ok"] is True)
        # текст ответа обязан остаться человекочитаемым контрактом эталона
        r = call(summary="готово", artifacts=[good])
        chk("human_readable_text_kept", str(r.get("text", "")).startswith("\u2713 Task completed"),
            r.get("text"))
        chk("session_context_echoed", r.get("session_id") == "s-test" and r.get("step") == 7, r)

    # ---------- 2. инструмент доступен модели ----------
    tj_path = os.path.join(REPO, "hive_agent", "tools.json")
    tj = io.open(tj_path, encoding="utf-8", errors="replace").read()
    try:
        schemas = json.loads(tj)
        names = [s.get("function", {}).get("name") for s in schemas]
        chk("tools_json_valid", True, "%d инструментов" % len(names))
        chk("finish_task_in_tools_json", "finish_task" in names)
        spec = [s for s in schemas if s.get("function", {}).get("name") == "finish_task"]
        params = (spec[0]["function"].get("parameters") or {}) if spec else {}
        props = params.get("properties") or {}
        chk("finish_task_schema_summary", "summary" in props, list(props))
        chk("finish_task_schema_required", "summary" in (params.get("required") or []),
            params.get("required"))
        chk("finish_task_schema_artifacts_array",
            (props.get("artifacts") or {}).get("type") == "array", props.get("artifacts"))
    except Exception as e:  # noqa: BLE001
        chk("tools_json_valid", False, "%s: %s" % (type(e).__name__, e))

    init_txt = io.open(os.path.join(REPO, "hive_agent", "tools", "__init__.py"),
                       encoding="utf-8", errors="replace").read()
    chk("finish_task_bound_in_registry", '"finish_task": finalize_tool.finish_task' in init_txt)
    chk("finalize_tool_imported", "from . import finalize_tool" in init_txt)
    chk("finish_task_not_write_tool", "finish_task" not in
        [ln for ln in init_txt.split("\n") if "WRITE_TOOLS" in ln])
    # err/ok: helpers.err(message) без kwargs — классическое «статически верно, падает вживую»
    if os.path.isfile(tool):
        src = io.open(tool, encoding="utf-8", errors="replace").read()
        chk("uses_common_err_not_helpers_err", "from ._common import err, ok" in src,
            "helpers.err не принимает kwargs -> TypeError при первом же отказе")

    # ---------- 3. выбор режима ----------
    try:
        from hive_agent.config import AgentConfig
        d = AgentConfig.from_dict({})
        chk("config_has_task_mode", hasattr(d, "task_mode"), "нет поля")
        chk("default_mode_is_longlive", getattr(d, "task_mode", None) == "longlive",
          "прежнее поведение должно сохраняться по умолчанию")
        chk("mode_once_from_config",
            AgentConfig.from_dict({"agent": {"task_mode": "once"}}).task_mode == "once")
        chk("mode_case_insensitive",
            AgentConfig.from_dict({"agent": {"task_mode": "ONCE"}}).task_mode == "once")
        chk("unknown_mode_falls_back",
            AgentConfig.from_dict({"agent": {"task_mode": "чушь"}}).task_mode == "longlive")
    except Exception as e:  # noqa: BLE001
        chk("config_has_task_mode", False, "%s: %s" % (type(e).__name__, e))

    loop = io.open(os.path.join(REPO, "hive_agent", "agent_loop.py"),
                   encoding="utf-8", errors="replace").read()
    chk("loop_reads_task_mode", 'getattr(self.cfg, "task_mode"' in loop)
    chk("loop_stop_reason_finalized", 'stop_reason="finalized"' in loop,
        "иначе выход цикла неотличим от «модель замолчала»")
    chk("loop_remembers_finalization", "_finalized" in loop)
    chk("loop_resets_finalization_per_run", "self._finalized = None" in loop,
        "поток переиспользуется: без сброса вторая задача «завершится», не начавшись")
    # остановка должна стоять ПОСЛЕ исполнения tool_calls, а не до
    i_exec = loop.find("self._handle_tool_call(session_id, tc, messages, step")
    i_stop = loop.find('stop_reason="finalized"')
    chk("loop_stops_after_tools_executed", 0 < i_exec < i_stop, (i_exec, i_stop))
    # и не должна срабатывать в longlive: проверяем наличие условия на once рядом
    window = loop[max(0, i_stop - 700):i_stop]
    chk("stop_gated_by_once_mode", '== "once"' in window, "в longlive цикл не должен останавливаться")

    print("== test_finish_task_mode: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""test_mode_slots_js.py (1f2e9eab v0.5.2 P0; 0.8.1 f32c37c9 R1-R7) — статическая
приёмка UI-моделей/режимов.

История: root cause 0.5.2 — renderModeSlots() брал модели из window.__st
(не существует) -> «не могу выбрать модель». 0.6.1 перенёс режим в level_opts
(«Режим работы агента (актуальный)») с селектами agent-m-*.
0.8.1 (HR 1fe4d90e R3): устаревший S7 (слоты renderModeSlots) УДАЛЕН по GO
человека; выбор моделей по ролям живёт ТОЛЬКО в level_opts (modeFillModels ->
agent-m-agent/agent-b/coordinator/worker), вкладка «Агент» удалена (R1),
«Модель (чат)» из настроек убрана (R6), «роль» из level_opts убрана (R5).

Тест статический (node в поставке нет). Запуск:
  python test_mode_slots_js.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0.
"""
import io
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(HERE)
JS = os.path.join(ROOT, "ui", "agent.js")
HTML = os.path.join(ROOT, "ui", "index.html")

PASS, FAIL = 0, 0


def chk(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS %s" % label + (" " + str(extra)[:90] if extra else ""))
    else:
        FAIL += 1
        print("  FAIL %s" % label + (" " + str(extra)[:150] if extra else ""))


def code_no_comments(text):
    # 0.8.1: убираем и блочные комментарии /* ... */ (маркеры удалений R3/R5
    # живут в комментариях и НЕ должны попадать в проверку «removed_*»)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    out = []
    for raw in text.splitlines():
        cut = raw.split("//", 1)[0]
        out.append(cut)
    return "\n".join(out)


def main():
    print("== test_mode_slots_js: repo=%s" % ROOT)
    if not os.path.isfile(JS):
        print("  FAIL agent.js not found: %s" % JS)
        return 1
    txt = io.open(JS, "r", encoding="utf-8", errors="replace").read()
    html = io.open(HTML, "r", encoding="utf-8", errors="replace").read()
    code = code_no_comments(txt)

    # 1) рантайм-код не трогает иллюзорную глобалку (исторический баг 0.5.2)
    bad = [i + 1 for i, l in enumerate(code.splitlines()) if "window.__st" in l]
    chk("no_runtime_window___st", not bad, bad)

    # 2) 0.8.1 R3: S7 удалён — ни определения, ни вызовов, ни DOM-ссылок
    for name in ("renderModeSlots", "renderWorkersCheckbox"):
        chk("removed_%s" % name, name not in code)
    for dom in ("set-mode-slots", "set-mode-info", "set-mode-warn",
                "set-workers-on", "set-chat-model", "agent-role"):
        chk("removed_dom_%s" % dom, ('"' + dom + '"') not in code)
    chk("removed_html_s7", ('id="set-mode"' not in html) and
        ('id="set-mode-slots"' not in html) and
        ('id="set-workers-on"' not in html) and
        ('id="set-chat-model"' not in html))
    chk("removed_html_agent_tab", ('data-tab="agent"' not in html) and
        ('id="tab-agent"' not in html))

    # 3) R4: выбор моделей по ролям ЖИВ (level_opts) и с метками моделей
    chk("modeFillModels_exists", "function modeFillModels" in code)
    m = re.search(r"function\s+modeFillModels\s*\(([^)]*)\)", code)
    chk("modeFillModels_takes_list", bool(m) and "list" in (m.group(1) if m else ""))
    chk("modeFillModels_tags", re.search(r"modeFillModels[\s\S]{0,900}mtags", code) is not None)
    for sel in ("agent-m-agent", "agent-m-agent-b", "agent-m-coordinator", "agent-m-worker"):
        chk("fills_%s" % sel, re.search(r'modeFillModels\(\$\("%s"\)' % sel, code) is not None)
    chk("loadModeBlock_on_settings", re.search(r'name === "settings"[\s\S]{0,200}loadModeBlock', code) is not None)

    # 4) сохранение level_opts живо (collectModeOpts) и role не шлётся
    chk("collectModeOpts_exists", "function collectModeOpts" in code)
    cm = re.search(r"function\s+collectModeOpts[\s\S]{0,2200}return opts", code)
    chk("collectModeOpts_no_role", bool(cm) and "opts.role" not in cm.group(0))
    chk("role_removal_comment", "R5" in txt)   # маркеры живут в комментариях

    # 5) settings payload: modes больше не шлём (R3), chat_model не шлём (R6)
    chk("payload_no_modes", not re.search(r"p\.modes\s*=", code))
    chk("payload_no_chatmodel", not re.search(r'slot:\s*"chat_model"', code))

    # 6) orchestration жив (serial/peer2peer — единственная «логика»)
    chk("renderOrchestration_kept", "function renderOrchestration" in code)

    # 7) не сломано принятое ранее
    for name in ("renderModelSelect", "modelKindLabel", "loadSettingsView"):
        chk("kept_" + name, name in txt)

    # 8) грубый синтаксис: баланс фигурных скобок в коде без комментариев
    op = code.count("{")
    cl = code.count("}")
    chk("braces_balanced", op == cl, "{=%d }=%d" % (op, cl))

    print("== test_mode_slots_js: PASS=%d FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

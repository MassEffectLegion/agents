# -*- coding: utf-8 -*-
"""apply_ui_p8_v0917.py — HIVE 0.9.17, P8 (UI-часть): выбор навыка при заведении задачи.

Пункт P8: в форме задачи (вкладка «Задачи») появляется <select id="task-skill">
«Навык»; значение уходит в payload task_create под именем `skill`
(бэкенд task_queue.skill + enqueue + agent_loop start skill — key_dsf4).

ИСТОЧНИК СПИСКА НАВЫКОВ — СУЩЕСТВУЮЩИЙ bridge-вызов, НЕ новый метод:
  api().settings_view() -> view.skills  (тот же ответ, что рисует раздел «Навыки»
  в настройках: agent.js renderSkills(v.skills, v.skill_active), 0.9.3 47aa6c4c).
  Карантинные навыки (sk.quarantine) в селект НЕ попадают — их выбор запрещён
  и в настройках (danger-сканер).

Якоря сверены file_read по 5ed01204_0916_work (29.12.2026):
  ui/index.html  — блок <label>Уровень работы <select id="tk-level">…</select></label>
                   (форма «Новая задача», вкладка #tab-tasks);
  ui/agent.js    — collectTaskPayload(): «max_minutes: taskVal("tk-min"),\n      level_opts: opts,\n    };»;
                   initTasks(): «on("tk-add", "click", taskAdd);»;
                   initTabs(): «if (name === "tasks" || name === "backlog" || name === "archive") {».

Формат: fail-closed anchor-patch (anchor РОВНО 1 вхождение, иначе sys.exit(2) и
ничего не пишется; .tmp -> os.replace; print("OK <file> <n> hunk(s) applied")).

Запуск:
  python apply_ui_p8_v0917.py [ROOT]
  ROOT по умолчанию = родитель каталога v05_dev (дерево 0917_work).
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# --------------------------------------------------------------------------- #
# 1) index.html: <select id="task-skill"> сразу после «Уровень работы»
# --------------------------------------------------------------------------- #
HTML_ANCHOR = (
    '            <label>Уровень работы\n'
    '              <select id="tk-level">\n'
    '                <option value="basic">базовый — 1 агент, 1 модель</option>\n'
    '                <option value="mid">средний — 1 агент, 2 модели (проверка качества)</option>\n'
    '                <option value="high">высокий — 3 агента + воркеры</option>\n'
    '              </select></label>\n'
)

HTML_REPL = HTML_ANCHOR + (
    '            <!-- 0.9.17 P8: навык задачи. Опции (кроме «без навыка») наполняет\n'
    '                 agent.js loadTaskSkills() из api().settings_view().skills —\n'
    '                 тот же bridge, что раздел «Навыки» в настройках. -->\n'
    '            <label>Навык\n'
    '              <select id="task-skill" title="навык (профиль компетенции) для этой задачи; пусто = без навыка">\n'
    '                <option value="">без навыка</option>\n'
    '              </select></label>\n'
)

# --------------------------------------------------------------------------- #
# 2) agent.js: payload задачи несёт `skill`
# --------------------------------------------------------------------------- #
JS_PAYLOAD_ANCHOR = (
    '      max_minutes: taskVal("tk-min"),\n'
    '      level_opts: opts,\n'
    '    };\n'
)

JS_PAYLOAD_REPL = (
    '      max_minutes: taskVal("tk-min"),\n'
    '      // 0.9.17 P8: навык задачи (пусто = без навыка); бэкенд: task_queue.skill\n'
    '      skill: taskVal("task-skill"),\n'
    '      level_opts: opts,\n'
    '    };\n'
)

# --------------------------------------------------------------------------- #
# 3) agent.js: функция loadTaskSkills() + вызов из initTasks()
# --------------------------------------------------------------------------- #
JS_INITTASKS_ANCHOR = (
    '  function initTasks() {\n'
    '    if (window.__hiveTasksInit) return;\n'
)

JS_INITTASKS_REPL = (
    '  /* 0.9.17 P8: список навыков для формы задачи.\n'
    '     Источник — СУЩЕСТВУЮЩИЙ bridge: api().settings_view() -> view.skills\n'
    '     (тот же, что рисует раздел «Навыки» в настройках, renderSkills).\n'
    '     Новых методов JsApi не вводим. Карантинные навыки (quarantine) в\n'
    '     селект не попадают — их выбор запрещён и в настройках. */\n'
    '  async function loadTaskSkills() {\n'
    '    const sel = $("task-skill");\n'
    '    if (!sel) return;\n'
    '    let r;\n'
    '    try { r = await api().settings_view(); } catch (e) { return; }\n'
    '    if (!r || !r.ok) return;\n'
    '    const list = (r.view || {}).skills || [];\n'
    '    const cur = sel.value || "";\n'
    '    sel.innerHTML = "";\n'
    '    const o0 = document.createElement("option");\n'
    '    o0.value = ""; o0.textContent = "без навыка";\n'
    '    sel.appendChild(o0);\n'
    '    list.forEach((sk) => {\n'
    '      if (!sk || !sk.name || sk.quarantine) return;\n'
    '      const o = document.createElement("option");\n'
    '      o.value = sk.name;\n'
    '      o.textContent = sk.name + (sk.description ? " — " + sk.description : "");\n'
    '      sel.appendChild(o);\n'
    '    });\n'
    '    if (cur) sel.value = cur;\n'
    '    if (sel.value !== cur) sel.value = "";\n'
    '  }\n'
    '\n'
    '  function initTasks() {\n'
    '    if (window.__hiveTasksInit) return;\n'
)

JS_TKADD_ANCHOR = '    on("tk-add", "click", taskAdd);\n'

JS_TKADD_REPL = (
    '    on("tk-add", "click", taskAdd);\n'
    '    loadTaskSkills();   // 0.9.17 P8: наполнить селект «Навык» (settings_view.skills)\n'
)

# --------------------------------------------------------------------------- #
# 4) agent.js: обновлять список навыков при входе на вкладку «Задачи»
# --------------------------------------------------------------------------- #
JS_TABS_ANCHOR = (
    '        if (name === "tasks" || name === "backlog" || name === "archive") {\n'
    '          loadTasksView(); startTasksPolling();\n'
    '        }\n'
)

JS_TABS_REPL = (
    '        if (name === "tasks" || name === "backlog" || name === "archive") {\n'
    '          loadTasksView(); startTasksPolling();\n'
    '          loadTaskSkills();   // 0.9.17 P8: свежий список навыков\n'
    '        }\n'
)

HUNKS = [
    (os.path.join("ui", "index.html"), HTML_ANCHOR, HTML_REPL),
    (os.path.join("ui", "agent.js"), JS_PAYLOAD_ANCHOR, JS_PAYLOAD_REPL),
    (os.path.join("ui", "agent.js"), JS_INITTASKS_ANCHOR, JS_INITTASKS_REPL),
    (os.path.join("ui", "agent.js"), JS_TKADD_ANCHOR, JS_TKADD_REPL),
    (os.path.join("ui", "agent.js"), JS_TABS_ANCHOR, JS_TABS_REPL),
]


def _die(code, msg):
    sys.stderr.write("FAIL: %s\n" % msg)
    sys.exit(code)


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        _die(2, "ROOT не найден: %s" % root)

    # --- 1. ПРОВЕРКА ВСЕХ ЯКОРЕЙ ДО ЗАПИСИ (fail-closed) ------------------- #
    texts = {}          # rel -> text
    counts = {}         # rel -> n hunks
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            _die(2, "файл не найден: %s" % path)
        if rel not in texts:
            with open(path, "r", encoding="utf-8", newline="") as f:
                texts[rel] = f.read()
            counts[rel] = 0
        n = texts[rel].count(anchor)
        if n != 1:
            _die(2, "anchor в %s встречается %d раз (нужно ровно 1): %r"
                 % (rel, n, anchor[:120]))
        texts[rel] = texts[rel].replace(anchor, repl, 1)
        counts[rel] += 1

    # --- 2. ЗАПИСЬ (tmp -> os.replace) ----------------------------------- #
    for rel, new in texts.items():
        path = os.path.join(root, rel)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied" % (rel, counts[rel]))

    # --- 3. КОНТРОЛЬ: id="task-skill" есть в html и упомянут в js --------- #
    html = texts.get(os.path.join("ui", "index.html"), "")
    js = texts.get(os.path.join("ui", "agent.js"), "")
    if 'id="task-skill"' not in html:
        _die(3, 'в ui/index.html нет id="task-skill"')
    if 'taskVal("task-skill")' not in js or "loadTaskSkills" not in js:
        _die(3, "в ui/agent.js нет taskVal(\"task-skill\")/loadTaskSkills")
    print("OK P8 applied: %d hunk(s)" % len(HUNKS))


if __name__ == "__main__":
    main()

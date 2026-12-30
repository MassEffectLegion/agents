# -*- coding: utf-8 -*-
"""apply_crlf_batch_v0917.py — SENIOR (alfa rest#19): CRLF-aware патчи P4, P8, P10-v2.

Проблема: ui/index.html и agent_tab.py хранятся с CRLF; скрипты сабов (P4, P8) и
моя первая версия P10-v2 писали якоря с LF -> anchor count=0 (fail-closed сработал
корректно, файлы НЕ повреждены — состояние до патча, проверено бэкапом 0917_work_pristine).

Семантика: для каждого файла (1) читаем bytes, (2) определяем EOL (CRLF/LF),
(3) нормализуем текст в LF, (4) fail-closed: ВСЕ якоря РОВНО 1, (5) replace,
(6) переводим обратно в EOL файла, (7) .tmp -> os.replace (bytes).

Якоря — дословно из apply_ui_p4_v0917.py / apply_ui_p8_v0917.py / apply_p10_v2_v0917.py
(сеньорские тексты замен НЕ меняются).
"""
from __future__ import annotations

import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

C = "\\"  # экранированный слэш в JS-строках сабов

# ============================ P4 (UI: без НАТО) ============================ #
P4_HUNKS = [
    (os.path.join("ui", "index.html"),
     '              <!-- 0.9.8 S5 (0b330c39): ручное имя агента (пусто = НАТО) -->\n'
     '              <label class="mode-cell" title="имя основного агента; пусто — автNombre из классификации НАТО">имя <input id="agent-custom-name" type="text" maxlength="24" placeholder="пусто = НАТО"></label>\n',
     '              <!-- 0.9.17 P4: ручное имя агента (пусто = по умолчанию alfa\\bravo\\charlie) -->\n'
     '              <label class="mode-cell" title="имя основного агента; если не введено — используется alfa\\bravo\\charlie, и так далее">имя <input id="agent-custom-name" type="text" maxlength="24" placeholder="по умолчанию: alfa\\bravo\\charlie (если не введено)"></label>\n'),
    (os.path.join("ui", "agent.js"),
     '    // 0.9.8 S5 (0b330c39): ручное имя агента (пусто = авто НАТО)\n',
     '    // 0.9.17 P4: ручное имя агента (пусто = по умолчанию alfa/bravo/charlie)\n'),
]

# ============================ P8 (UI: навык задачи) ========================= #
P8_HTML_ANCHOR = (
    '            <label>Уровень работы\n'
    '              <select id="tk-level">\n'
    '                <option value="basic">базовый — 1 агент, 1 модель</option>\n'
    '                <option value="mid">средний — 1 агент, 2 модели (проверка качества)</option>\n'
    '                <option value="high">высокий — 3 агента + воркеры</option>\n'
    '              </select></label>\n'
)
P8_HTML_REPL = P8_HTML_ANCHOR + (
    '            <!-- 0.9.17 P8: навык задачи. Опции (кроме «без навыка») наполняет\n'
    '                 agent.js loadTaskSkills() из api().settings_view().skills —\n'
    '                 тот же bridge, что раздел «Навыки» в настройках. -->\n'
    '            <label>Навык\n'
    '              <select id="task-skill" title="навык (профиль компетенции) для этой задачи; пусто = без навыка">\n'
    '                <option value="">без навыка</option>\n'
    '              </select></label>\n'
)
P8_HUNKS = [
    (os.path.join("ui", "index.html"), P8_HTML_ANCHOR, P8_HTML_REPL),
    (os.path.join("ui", "agent.js"),
     '      max_minutes: taskVal("tk-min"),\n'
     '      level_opts: opts,\n'
     '    };\n',
     '      max_minutes: taskVal("tk-min"),\n'
     '      // 0.9.17 P8: навык задачи (пусто = без навыка); бэкенд: task_queue.skill\n'
     '      skill: taskVal("task-skill"),\n'
     '      level_opts: opts,\n'
     '    };\n'),
    (os.path.join("ui", "agent.js"),
     '  function initTasks() {\n'
     '    if (window.__hiveTasksInit) return;\n',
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
     '  \n'
     '  function initTasks() {\n'
     '    if (window.__hiveTasksInit) return;\n'),
    (os.path.join("ui", "agent.js"),
     '    on("tk-add", "click", taskAdd);\n',
     '    on("tk-add", "click", taskAdd);\n'
     '    loadTaskSkills();   // 0.9.17 P8: наполнить селект «Навык» (settings_view.skills)\n'),
    (os.path.join("ui", "agent.js"),
     '        if (name === "tasks" || name === "backlog" || name === "archive") {\n'
     '          loadTasksView(); startTasksPolling();\n'
     '        }\n',
     '        if (name === "tasks" || name === "backlog" || name === "archive") {\n'
     '          loadTasksView(); startTasksPolling();\n'
     '          loadTaskSkills();   // 0.9.17 P8: свежий список навыков\n'
     '        }\n'),
]

# ============================ P10-v2 (senior: дефолт 500k) ================== #
P10_HUNKS = [
    ("api_core.py",
     '    "gen_model": "qwen-image-2.1-turbo-df",\n'
     '    "max_tokens": 2048,\n'
     '    "temperature": 0.7,\n',
     '    "gen_model": "qwen-image-2.1-turbo-df",\n'
     '    "max_tokens": 500000,  # 0.9.17 P10 (GO человека ff2efdbb): дефолт 0.5M; live: prod-API 200 @500k\n'
     '    "temperature": 0.7,\n'),
    (os.path.join("hive_agent", "config.py"),
     '    max_tokens: int = 4096\n',
     '    max_tokens: int = 500000  # 0.9.17 P10 (GO человека ff2efdbb): дефолт 0.5M\n'),
    (os.path.join("hive_agent", "config.py"),
     '        c.max_tokens = int(agent.get("max_tokens", 4096))\n',
     '        c.max_tokens = int(agent.get("max_tokens", 500000))\n'),
    ("agent_tab.py",
     '    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 262144),\n',
     '    for key, lo, hi in (("max_steps", 1, 300), ("max_tokens", 256, 1048576),\n'),
    ("agent_tab.py",
     '        "max_tokens": int(agent.get("max_tokens", 4096)),\n',
     '        "max_tokens": int(agent.get("max_tokens", 500000)),\n'),
    ("agent_tab.py",
     '    toks_var = tk.IntVar(value=int(agent_cfg.get("max_tokens", 4096)))\n',
     '    toks_var = tk.IntVar(value=int(agent_cfg.get("max_tokens", 500000)))\n'),
    (os.path.join("ui", "agent.js"),
     'if ($("agent-max-tokens")) $("agent-max-tokens").value = s.max_tokens || 4096;\n',
     'if ($("agent-max-tokens")) $("agent-max-tokens").value = s.max_tokens || 500000;\n'),
    (os.path.join("ui", "agent.js"),
     '  max_tokens: ($("agent-max-tokens") && parseInt($("agent-max-tokens").value, 10)) || 4096,\n',
     '  max_tokens: ($("agent-max-tokens") && parseInt($("agent-max-tokens").value, 10)) || 500000,\n'),
    (os.path.join("ui", "agent.js"),
     '  max_tokens: parseInt($("agent-max-tokens").value, 10) || 4096,\n',
     '  max_tokens: parseInt($("agent-max-tokens").value, 10) || 500000,\n'),
]

ALL_HUNKS = {"P4": P4_HUNKS, "P8": P8_HUNKS, "P10v2": P10_HUNKS}


def _die(code, msg):
    sys.stderr.write("FAIL: %s\n" % msg)
    sys.exit(code)


def apply_group(root, name):
    hunks = ALL_HUNKS[name]
    files = {}  # rel -> (raw_bytes, eol, text_lf)
    # 1) читаем + нормализуем
    for rel, anchor, repl in hunks:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            _die(2, "файл не найден: %s" % rel)
        if rel not in files:
            raw = open(path, "rb").read()
            eol = "CRLF" if b"\r\n" in raw else "LF"
            text_lf = raw.replace(b"\r\n", b"\n").decode("utf-8")
            files[rel] = [path, raw, eol, text_lf]
    # 2) fail-closed: все якоря
    for rel, anchor, repl in hunks:
        n = files[rel][3].count(anchor)
        if n != 1:
            _die(2, "%s: якорь в %s встретился %d раз (нужно 1): %r"
                 % (name, rel, n, anchor[:100]))
    # 3) replace
    for rel, anchor, repl in hunks:
        files[rel][3] = files[rel][3].replace(anchor, repl, 1)
    # 4) запись с восстановлением EOL
    for rel, (path, raw, eol, text_lf) in files.items():
        out = text_lf.encode("utf-8")
        if eol == "CRLF":
            out = out.replace(b"\n", b"\r\n")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s: %s (%s сохранён)" % (rel, name, eol))


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        _die(2, "ROOT не найден: %s" % root)
    apply_group(root, "P4")
    apply_group(root, "P8")
    apply_group(root, "P10v2")
    print("OK CRLF-batch: P4+P8+P10v2 применены")


if __name__ == "__main__":
    main()

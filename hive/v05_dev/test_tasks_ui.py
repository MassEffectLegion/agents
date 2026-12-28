# -*- coding: utf-8 -*-
"""test_tasks_ui.py — экран «Задачи» (v0.5.2, задача 1f2e9eab, п.5 приёмки 199251a8).

Node в портативной поставке нет, поэтому тест статический + мостовой: он ловит ровно
тот класс дефектов, из-за которого люди месяцами видят «кнопка есть, а не работает».

Что проверяется (и почему это не декорация):
 1. Мост: 7 методов task_* объявлены в JsApi._JS_METHODS (agent_tab.py) — иначе JS
    получит undefined и вкладка умрёт молча.
 2. Имена: каждый вызов api().task_X() в ui/agent.js существует в _JS_METHODS.
    Из-за расхождения имён жил дефект «нельзя выбрать модель» (a09c7af): Python-тесты
    JS не исполняют, и опечатка в имени переменной не краснела нигде.
 3. DOM: каждый $("tk-...") / taskVal("tk-...") из JS имеет id="tk-..." в index.html.
    Это ловит «JS ищет элемент, которого в разметке нет» (в v1 патча так потерялась
    кнопка «Разбудить»: task_wake был в бэкенде, но нажать его было нельзя).
 4. Вкладки: кнопка data-tab="tasks" + панель id="tab-tasks" + этот id в списке
    панелей initTabs. Без пункта в списке панель физически не переключается
    («сделал вкладку, её не видно»).
 5. Инициализация: initTasks() вызывается в init(); опрос экрана не работает, если
    startTasksPolling нигде не вызывается, и обязан останавливаться (stopTasksPolling),
    иначе 2-секундный тик грузит процесс навсегда после ухода с вкладки.
 6. Логика счётчика: подсчёт «открытых» не может быть вида `!LIST.indexOf(...) >= 0`
    (из-за приоритета операторов `!` берётся от индекса -> в «открытые» попадают
    done/failed, и человек видит недостоверное число).
 7. Рантайм-код agent.js не обращается к window.__st (такого объекта нет).
 8. Скобки: баланс {} / () / [] в agent.js после вставки блока (вставка с незакрытой
    скобкой ломает всю вкладку, а не только новый экран).
 9. CSS: каждый класс, использованный в панели tab-tasks, объявлен в style.css
    (иначе панель выглядит как свалка — «работает, но некрасиво» тоже дефект).

Запуск:  python v05_dev/test_tasks_ui.py [путь_к_репозиторию]
Без аргумента — репозиторий = родитель каталога v05_dev (то есть этот клон).
Код выхода 0 = всё зелёное.
"""
import io
import os
import re
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

P_HTML = os.path.join(REPO, "ui", "index.html")
P_JS = os.path.join(REPO, "ui", "agent.js")
P_CSS = os.path.join(REPO, "ui", "style.css")
P_TAB = os.path.join(REPO, "agent_tab.py")

PASS, FAIL = [], []


def ok(name):
    PASS.append(name)


def bad(name, why=""):
    FAIL.append("%s%s" % (name, (" — " + why) if why else ""))


def check(cond, name, why=""):
    ok(name) if cond else bad(name, why)


def read(path):
    if not os.path.exists(path):
        print("НЕТ ФАЙЛА %s — тест не применим к этому репозиторию" % path)
        sys.exit(2)
    return io.open(path, encoding="utf-8", errors="replace").read()


# ---------------------------------------------------------------- strip JS ----
def strip_js(text):
    """Убрать комментарии, строки и regex-литералы — оставить исполняемый код.

    Regex-литералы обязательны: в agent.js есть replace(/[&<>"']/g, ...), и без
    их распознавания кавычка внутри регулярки «съедает» кусок кода, из-за чего
    проверка баланса скобок падает на ЧИСТОМ файле (ложный FAIL = тесту не верят).
    """
    out, i, n, last_sig = [], 0, len(text), ""
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in ("\"", "'", "`"):
            q, i = c, i + 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == q:
                    i += 1
                    break
                i += 1
            last_sig = q
            out.append(" ")
            continue
        if c == "/" and (last_sig == "" or last_sig in "(,=:[!&|?{};+-*%~^<>"):
            # regex-литерал: читаем до незакрытого '/', учитывая класс [...]
            i += 1
            in_cls = False
            while i < n:
                ch = text[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == "[":
                    in_cls = True
                elif ch == "]":
                    in_cls = False
                elif ch == "/" and not in_cls:
                    i += 1
                    break
                i += 1
            last_sig = "/"
            out.append("0")     # регэксп — «значение», скобок не даёт
            continue
        if not c.isspace():
            last_sig = c
        out.append(c)
        i += 1
    return "".join(out)


def panel_slice(html):
    """Только разметка панели tab-tasks (от её div до следующего tab-panel)."""
    m = re.search(r'<div id="tab-tasks"', html)
    if not m:
        return ""
    nxt = html.find('<div id="tab-', m.end())
    return html[m.start():nxt if nxt > 0 else len(html)]


def main():
    html, js, css, tab = read(P_HTML), read(P_JS), read(P_CSS), read(P_TAB)
    code = strip_js(js)
    panel = panel_slice(html)

    # 1. мост ------------------------------------------------------------
    methods = set(re.findall(r'"(task_[a-z_]+)"\s*:', tab))
    for name in ("task_view", "task_create", "task_history", "task_answer",
                 "task_close", "task_ask", "task_wake"):
        check(name in methods, "мост объявляет %s" % name, "нет в _JS_METHODS (agent_tab.py)")

    # 2. имена вызовов ---------------------------------------------------
    used = set(re.findall(r"api\(\)\.(task_[a-z_]+)", js))
    check(bool(used), "JS вызывает методы моста", "ни одного api().task_*")
    for name in sorted(used - methods):
        bad("вызов %s согласован с мостом" % name, "в JS есть, в _JS_METHODS нет")
    if used and used <= methods:
        ok("все %d вызовов api().task_* согласованы с _JS_METHODS" % len(used))

    # 3. DOM: id из JS живут в разметке ---------------------------------
    js_ids = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', js)) | \
             set(re.findall(r'taskVal\("([A-Za-z0-9_-]+)"\)', js))
    dom_ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
    tk_ids = {i for i in js_ids if i.startswith("tk-")}
    check(bool(tk_ids), "JS обращается к элементам экрана задач", "не найдено ни одного tk-*")
    for name in sorted(tk_ids - dom_ids):
        bad("элемент #%s существует в разметке" % name, "JS его ищет, в index.html нет id")
    if tk_ids and tk_ids <= dom_ids:
        ok("все %d элементов tk-*, которые ищет JS, есть в index.html" % len(tk_ids))
    for must in ("tk-title", "tk-prompt", "tk-level", "tk-priority", "tk-board",
                 "tk-questions", "tk-history", "tk-sleep", "tk-wake", "tk-broken",
                 "tk-add", "tk-sched", "tk-cost", "tk-min", "tk-count", "tk-hint",
                 "tk-refresh"):
        check(must in dom_ids, "разметка содержит #%s" % must)

    # 4. вкладки ---------------------------------------------------------
    check('data-tab="tasks"' in html, "есть кнопка вкладки data-tab=\"tasks\"")
    check('id="tab-tasks"' in html, "есть панель id=\"tab-tasks\"")
    # список панелей ищем в ИСХОДНИКЕ: strip_js вычищает строковые литералы,
    # и поиск по code никогда бы ничего не нашёл (тест краснел бы на верном коде).
    m = re.search(r'\[[^\]]*?"tab-chat"[^\]]*?\]\.forEach', js)
    check(bool(m) and "tab-tasks" in (m.group(0) if m else ""),
          "панель «tab-tasks» в списке панелей initTabs",
          "без этого вкладки не переключаются (список был захардкожен)")
    if m:
        ok("список панелей initTabs: " + " ".join(m.group(0).split())[:80])

    # 5. инициализация и опрос ------------------------------------------
    for fn in ("loadTasksView", "renderTasksView", "renderTaskBoard", "renderTaskQuestions",
               "taskAdd", "collectTaskPayload", "closeTask", "askTask", "showTaskHistory",
               "startTasksPolling", "stopTasksPolling", "initTasks"):
        check(("function %s(" % fn) in code, "в agent.js объявлена %s()" % fn)
    check(re.search(r"\binitTasks\(\)", code) is not None, "initTasks() вызывается",
          "объявлена, но не вызывается — обработчики не навешаны")
    check(code.count("startTasksPolling") >= 2,
          "startTasksPolling() вызывается (объявление + вызов из обработчика вкладок)",
          "объявлен один раз — опрос никто не запускает")
    check("stopTasksPolling()" in code, "опрос умеет останавливаться (stopTasksPolling)")
    check("setInterval" in code and "2000" in code, "опрос экрана задач = 2 с")

    # 6. подсчёт открытых -----------------------------------------------
    check("indexOf(t.status) >= 0" not in code or "TASK_DONE_STATUSES" in code,
          "счётчик «открытых» не использует битое !LIST.indexOf(...) >= 0")
    check(not re.search(r"!\s*\[[^\]]*\]\.indexOf\([^)]*\)\s*>=\s*0", code),
          "нет выражений вида !LIST.indexOf(...) >= 0",
          "из-за приоритета операторов в «открытые» попадают done/failed")

    # 7. window.__st -----------------------------------------------------
    check("window.__st" not in code, "в рантайм-коде нет window.__st",
          "такого объекта нет -> слоты молча пустые (дефект, чинившийся в a09c7af)")

    # 8. баланс скобок ---------------------------------------------------
    for op, cl, nm in (("{", "}", "{}"), ("(", ")", "()"), ("[", "]", "[]")):
        a, b = code.count(op), code.count(cl)
        check(a == b, "баланс %s в agent.js" % nm, "%s %d против %s %d" % (op, a, cl, b))

    # 9. CSS -------------------------------------------------------------
    classes = set(re.findall(r'class="([^"]+)"', panel))
    flat = set()
    for c in classes:
        for token in c.split():
            if "{" not in token:            # шаблонные вставки не отсюда
                flat.add(token)
    for c in re.findall(r'classList\.(?:add|toggle|remove)\("([^"]+)"\)', js):
        flat.add(c)
    for c in ("hidden", "hint"):
        flat.add(c)
    missing = sorted(c for c in flat if ("." + c) not in css)
    check(not missing, "все классы панели «Задачи» объявлены в style.css",
          "нет в CSS: " + ", ".join(missing[:8]) if missing else "")
    check(".tk-board" in css, "стили доски (.tk-board) добавлены")

    print("экран «Задачи»: PASS=%d FAIL=%d (репозиторий %s)" % (len(PASS), len(FAIL), REPO))
    for f in FAIL:
        print("  FAIL:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())

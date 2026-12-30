# -*- coding: utf-8 -*-
"""apply_0918_pskills.py — 0.9.18 P-SKILLS-DIR: каталог навыков в БД + «Инициализация».

ТЗ 0.9.18 P-SKILLS-DIR (мастер 40e8a200_0918_apply_master.md, раздел P-SKILLS-DIR):
  * hive_agent/skills.py — skills_dirs() (L73) имел 3 кандидата, и человек видел
    путь вида `...\\_MEI00004bec2\\v05_dev\\skills` (временный каталог PyInstaller).
    Стало: приоритет 0 = app_settings `skills.dir` (пусто = прежнее поведение,
    нулевая регрессия).
  * v05_dev/kg_settings.py — НОВЫЙ set_skills_dir(path, init_examples) +
    секция skills_dir в get_view() (UI показывает настроенный/действующий путь).
  * ui/index.html — в вкладке «Навыки» кнопка «Инициализация» (sk-init).
  * ui/agent.js — skillsInit() + обработчик в initSkillsTab (L1139).
  * agent_tab.py — JsApi skills_init (диалог каталога -> mkdir + 3 примера +
    запись skills.dir в БД; паттерн _js_skill_add_dir/webview).

СМЫСЛ «ИНИЦИАЛИЗАЦИИ» (по ТЗ): каталог -> mkdir + 3×create_example
(security/doc_writer/postgres_expert) + запись skills.dir. Примеры пишем через
skills._example_md() В ВЫБРАННЫЙ каталог напрямую (create_example(kind, hint)
положил бы их в hint/skills, а не в hint — см. skills_root L86).

ФАКТЫ, СВЕРЕННЫЕ ПО КОДУ 0.9.17 (не догадки):
  * skills_dirs L73: [config_dir_hint/skills, <pkg>/../v05_dev/skills, <pkg>/../skills],
    фильтр isdir; skills_root = dirs[0].
  * create_example L305: root = skills_root(hint, create=True), пишет <root>/<k>/SKILL.md,
    EXAMPLES = security|doc_writer|postgres_expert; _example_md(kind) возвращает md.
  * get_view уже отдаёт "skills": skills_list (list_skills(hint)) — не трогаем.
  * settings_store.effective_config(cfg_path) -> dict|None (None = слоя нет).

Семантика (эталон v05_dev/apply_c3_p3_v0917.py, он же в apply_0918_pvis.py):
  bytes -> детект EOL -> LF-норм -> fail-closed: ВСЕ якоря РОВНО 1 (count != 1 ->
  print FAIL + return 2, файл НЕ тронут) -> replace -> возврат EOL -> .tmp ->
  os.replace. Печать: OK <file> <n> hunk(s) applied (EOL=...).

Запуск:
  python apply_0918_pskills.py --dry-run
  python apply_0918_pskills.py [путь_к_дереву]      # default 5ed01204_0917_work
Порядок прогона 0.9.18: pint -> pvis -> pmcp -> pskills -> pcfg -> ver.
ХАНКИ НАПИСАНЫ ТАК, ЧТО НЕ ПЕРЕКРЫВАЮТСЯ с pint/pvis/pmcp (другие якоря) —
скрипт применим и на чистом дереве 0.9.17, и после них.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

# =========================== hive_agent/skills.py ========================= #
# Hunk 1: приоритет 0 = skills.dir из app_settings.
SK_DIRS_ANCHOR = r'''    3) skills/ рядом с пакетом.
    """
    out = []
    if config_dir_hint:
        out.append(os.path.join(str(config_dir_hint), "skills"))
'''

SK_DIRS_REPL = r'''    3) skills/ рядом с пакетом.

    0.9.18 P-SKILLS-DIR (HTQ a2b42ef8): приоритет 0 — app_settings `skills.dir`
    (его задаёт человек кнопкой «Инициализация»). Пусто / нет БД / каталог
    недоступен = NOTHING не меняется (нулевая регрессия).
    """
    out = []
    _db = _db_skills_dir(config_dir_hint)
    if _db:
        out.append(_db)
    if config_dir_hint:
        out.append(os.path.join(str(config_dir_hint), "skills"))
'''

# Hunk 2: helper чтения skills.dir из БД (перед skills_dirs).
SK_HELPER_ANCHOR = r'''def skills_dirs(config_dir_hint=None):
'''

SK_HELPER_REPL = r'''def _db_skills_dir(config_dir_hint=None) -> str:
    """0.9.18 P-SKILLS-DIR: каталог навыков из app_settings (ключ skills.dir).

    Тихая неудача -> "" (нет БД/ключа/каталога = прежний порядок поиска).
    Читаем через settings_store.effective_config — тот же источник правды, что
    load_config (0.9.17 P1); watcher (<=1.5 c) даёт подхват без перезапуска.
    """
    try:
        hint = str(config_dir_hint or "").strip()
        if not hint:
            return ""
        cfg_path = os.path.join(hint, "config.json")
        if not os.path.isfile(cfg_path):
            return ""
        from . import settings_store as _ss
        eff = _ss.effective_config(cfg_path) or {}
        sec = eff.get("skills") or {}
        d = str(sec.get("dir") or "").strip() if isinstance(sec, dict) else ""
        return d if (d and os.path.isdir(d)) else ""
    except Exception:  # noqa: BLE001
        return ""


def skills_dirs(config_dir_hint=None):
'''

# ========================= v05_dev/kg_settings.py ========================= #
# Hunk 3: helper для view (перед now(), чтобы не зависеть от хунков P-INT).
KG_HELPER_ANCHOR = r'''def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
'''

KG_HELPER_REPL = r'''def _skills_dir_view(cfg: dict | None = None) -> dict:
    """0.9.18 P-SKILLS-DIR: что UI показывает про каталог навыков.

    configured = что записано в БД (skills.dir);
    effective  = он же, если каталог реально существует;
    is_default = True, когда настройки нет (навыки ищутся по прежним 3 кандидатам,
                 и человек видит временный путь _MEIxxxx — кнопка «Инициализация»).
    """
    out = {"configured": "", "effective": "", "is_default": True}
    try:
        sec = (cfg or {}).get("skills") or {}
        d = str(sec.get("dir") or "").strip() if isinstance(sec, dict) else ""
        out["configured"] = d
        out["is_default"] = not bool(d)
        out["effective"] = d if (d and os.path.isdir(d)) else ""
    except Exception:  # noqa: BLE001
        pass
    return out


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
'''

# Hunk 4: секция skills_dir в возвращаемом dict get_view().
# ЯКОРЬ ОТЛИЧЕН от P-VIS (тот вставляет между mcp_servers и skill) — перекрытия нет.
KG_RET_ANCHOR = r'''            "skill": skill,
            "skills": skills_list,
            "skill_active": skill,
'''

KG_RET_REPL = r'''            "skill": skill,
            "skills": skills_list,
            "skill_active": skill,
            # 0.9.18 P-SKILLS-DIR: каталог навыков из БД (пусто = прежний поиск)
            "skills_dir": _skills_dir_view(cfg),
'''

# Hunk 5: НОВЫЙ метод set_skills_dir (перед set_tools_allowed).
KG_SET_ANCHOR = r'''    def set_tools_allowed(self, tools: list[str]) -> dict:
'''

KG_SET_REPL = r'''    def set_skills_dir(self, path: str, init_examples: bool = False) -> dict:
        """0.9.18 P-SKILLS-DIR: каталог навыков человека (app_settings skills.dir).

        Пустая строка = сброс (возврат к прежнему порядку skills_dirs).
        init_examples=True -> mkdir + 3 примера (security/doc_writer/postgres_expert)
        ПРЯМО в выбранный каталог (не в <каталог>/skills: skills_dirs кладёт
        skills.dir как ГОТОВЫЙ корень навыков, см. hive_agent/skills.py).
        Запись — черновик overrides (как остальные set_*), config.json/БД трогает
        только явное «Сохранить».
        """
        p = str(path or "").strip().strip('"').rstrip("\\/")
        if not p:
            self.overrides["skills.dir"] = ""
            return {"skills_dir": "", "reset": True, "created": []}
        if not os.path.isdir(p):
            try:
                os.makedirs(p, exist_ok=True)
            except Exception as ex:  # noqa: BLE001
                raise SettingsError("каталог создать недоступно: %s (%s: %s)"
                                    % (p, type(ex).__name__, ex))
        made = []
        if init_examples:
            try:
                from hive_agent import skills as _sk
                for k in ("security", "doc_writer", "postgres_expert"):
                    d = os.path.join(p, k)
                    fp = os.path.join(d, "SKILL.md")
                    try:
                        os.makedirs(d, exist_ok=True)
                        if not os.path.isfile(fp):
                            with open(fp, "w", encoding="utf-8", newline="\n") as f:
                                f.write(_sk._example_md(k))
                        made.append(k)
                    except Exception:  # noqa: BLE001
                        continue
            except Exception:  # noqa: BLE001
                made = []
        self.overrides["skills.dir"] = p
        return {"skills_dir": p, "created": made, "examples": bool(init_examples)}

    def set_tools_allowed(self, tools: list[str]) -> dict:
'''

# ============================== ui/index.html ============================= #
# Hunk 6: кнопка «Инициализация» в вкладке «Навыки» (рядом с полем каталога).
HTML_ANCHOR = r'''            <div class="tk-row">
              <label>Каталог навыков <input id="sk-dir" type="text" readonly placeholder="(путь появится после загрузки)"></label>
              <button id="sk-dir-open" class="btn-ghost" type="button" title="Открыть каталог навыков">📂</button>
            </div>
'''

HTML_REPL = HTML_ANCHOR + r'''            <!-- 0.9.18 P-SKILLS-DIR (HTQ a2b42ef8): каталог навыков человека.
                 «Инициализация» = выбрать каталог -> mkdir + 3 примера навыка +
                 запись skills.dir в app_settings (горячий подхват <=1.5 с).
                 Пока не настроен — навыки ищутся по прежним кандидатам и путь
                 может быть временным (_MEIxxxx из PyInstaller): это и лечим. -->
            <div class="tk-row">
              <button id="sk-init" class="btn-secondary" type="button">⚙ Инициализация каталога навыков…</button>
              <span id="sk-init-hint" class="hint"></span>
            </div>
'''

# =============================== ui/agent.js ============================== #
# Hunk 7: skillsInit() (перед initSkillsTab L1139).
JS_FUNC_ANCHOR = r'''  function initSkillsTab() {
    if (window.__hiveSkillsTabInit) return;
'''

JS_FUNC_REPL = r'''  // 0.9.18 P-SKILLS-DIR: инициализация каталога навыков человека.
  function skillsInit() {
    const hint = $("sk-init-hint");
    const setHint = (t, isErr) => {
      if (!hint) return;
      hint.textContent = t || "";
      hint.style.color = isErr ? "#f08080" : "";
    };
    const fn = skillsApi("skills_init");
    if (!fn) { setHint("инициализация: метод skills_init ещё не добавлен бэкендом (0.9.18)", true); return; }
    setHint("выберите каталог навыков в диалоге…");
    fn(true).then((r) => {
      if (!r || !r.ok) { setHint((r && r.error) || "не инициализировано", true); return; }
      const d = $("sk-dir");
      if (d) d.value = r.dir || "";
      setHint("✓ каталог " + (r.dir || "") + (r.created && r.created.length
        ? ("; созданы примеры: " + r.created.join(", ")) : "") + " — нажмите «Сохранить»");
      loadSkillsTab();
    }).catch((e) => setHint("skills_init: " + e, true));
  }

  function initSkillsTab() {
    if (window.__hiveSkillsTabInit) return;
'''

# Hunk 8: навешиваем обработчик.
JS_ON_ANCHOR = r'''    on("sk-add-dir", "click", () => skillAddDir());
'''

JS_ON_REPL = r'''    on("sk-add-dir", "click", () => skillAddDir());
    on("sk-init", "click", () => skillsInit());   // 0.9.18 P-SKILLS-DIR
'''

# =============================== agent_tab.py ============================= #
# Hunk 9: JsApi skills_init (диалог каталога -> kg_settings.set_skills_dir).
# Паттерн — _js_skill_add_dir (webview.create_file_dialog FOLDER) + _p6_skills_hint.
AT_FUNC_ANCHOR = r'''def _js_skill_delete(self, name=""):
    """0.9.17 P6-бэк: удалить навык (каталог навыка или legacy yaml)."""
'''

AT_FUNC_REPL = r'''def _js_skills_init(self, init_examples=True):
    """0.9.18 P-SKILLS-DIR: «Инициализация» каталога навыков.

    Спрашиваем каталог у человека (webview FOLDER, как _js_skill_add_dir) ->
    set_skills_dir(path, init_examples) в черновике настроек: mkdir + 3 примера
    + app_settings skills.dir. Человек затем жмёт «Сохранить» (атомарно, БД +
    dump config.json) и hot-reload подхватывает каталог <=1.5 с.
    """
    try:
        import webview
        win = webview.windows[0] if webview.windows else None
        if win is None:
            return {"ok": False, "error": "нет окна"}
        res = win.create_file_dialog(_dialog_kind("FOLDER"))
        if isinstance(res, (list, tuple)):
            d = str(res[0]) if res else ""
        else:
            d = str(res or "")
        if not d:
            return {"ok": False, "error": "каталог не выбран"}
        svc = _v05_settings_svc(self)
        r = svc.set_skills_dir(d, init_examples=bool(init_examples))
        _v05_cache(self).pop("settings", None)
        try:
            self.svc.log("skills init: dir=%s created=%s"
                         % (r.get("skills_dir", ""), r.get("created", [])))
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "dir": r.get("skills_dir", ""),
                "created": r.get("created", []), "examples": r.get("examples", False)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_skill_delete(self, name=""):
    """0.9.17 P6-бэк: удалить навык (каталог навыка или legacy yaml)."""
'''

# Hunk 10: регистрация (якорь НЕ пересекается с P-INT, который правит хвост dict).
AT_REG_ANCHOR = r'''    "skill_add_dir": _js_skill_add_dir,
'''

AT_REG_REPL = r'''    "skill_add_dir": _js_skill_add_dir,
    # 0.9.18 P-SKILLS-DIR (HTQ a2b42ef8): «Инициализация» каталога навыков
    "skills_init": _js_skills_init,
'''

HUNKS = [
    (os.path.join("hive_agent", "skills.py"), SK_HELPER_ANCHOR, SK_HELPER_REPL),
    (os.path.join("hive_agent", "skills.py"), SK_DIRS_ANCHOR, SK_DIRS_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_HELPER_ANCHOR, KG_HELPER_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_RET_ANCHOR, KG_RET_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_SET_ANCHOR, KG_SET_REPL),
    (os.path.join("ui", "index.html"), HTML_ANCHOR, HTML_REPL),
    (os.path.join("ui", "agent.js"), JS_FUNC_ANCHOR, JS_FUNC_REPL),
    (os.path.join("ui", "agent.js"), JS_ON_ANCHOR, JS_ON_REPL),
    (os.path.join("agent_tab.py"), AT_FUNC_ANCHOR, AT_FUNC_REPL),
    (os.path.join("agent_tab.py"), AT_REG_ANCHOR, AT_REG_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.18 P-SKILLS-DIR: каталог навыков в БД + «Инициализация» (fail-closed apply)")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.17 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

    by_file = {}
    for rel, anchor, repl in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl))

    # ---- FAIL-CLOSED: сначала сверяем ВСЕ якоря, потом пишем ----
    plans = []
    for rel, hunks in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % rel)
            return 2
        raw, eol, text = _read(path)
        for i, (anchor, repl) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n != 1:
                print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)"
                      % (rel.replace(os.sep, "/"), i, n))
                return 2
        plans.append((rel, path, eol, text, hunks))

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK P-SKILLS-DIR: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (len(HUNKS), len(plans)))
        return 0

    # ---- запись: LF-норм -> replace -> возврат EOL -> .tmp -> os.replace ----
    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(hunks),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK P-SKILLS-DIR applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

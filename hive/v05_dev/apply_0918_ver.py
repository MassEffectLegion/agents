# -*- coding: utf-8 -*-
"""apply_0918_ver.py — 0.9.18: APP_VERSION + метки версии в UI.

ТЗ 0.9.18 (мастер 40e8a200_0918_apply_master.md, «КРИТЕРИИ DONE»):
  APP_VERSION 0.9.17 -> 0.9.18 (единственный источник истины — hive_client.py L52)
  + метка версии в UI (brand-строка шапки).

КАК СДЕЛАНО ЧЕСТНО:
  * hive_client.py — одна правка: `APP_VERSION = "0.9.17"  #` -> `0.9.18` с
    коротким комментарием релиза; прежний «хвост истории» версий сохранён.
  * ui/index.html — в шапке (`<span class="brand">hive</span>`) статичная метка
    `v0.9.18`: она верна всегда, даже если бэкенд не ответил.
  * ui/agent.js — ПРОГРЕССИВНОЕ уточнение: renderAppVersion() спрашивает новый
    JsApi app_version() и, если бэкенд его отдаёт, переклеивает метку (защита от
    расхождения «статик vs APP_VERSION»). Молча оставляем статик, если метода нет.
  * agent_tab.py — JsApi app_version(): APP_VERSION из модуля клиента
    (тот же _client_module(), что чинил mёртвые кнопки в 0.3.2 f89fbdcb).

Запуск:
  python apply_0918_ver.py --dry-run
  python apply_0918_ver.py [путь_к_дереву]           # default 5ed01204_0917_work
Порядок прогона 0.9.18: pint -> pvis -> pmcp -> pskills -> pcfg -> ver.
ЯКОРЯ НЕ ПЕРЕКРЫВАЮТСЯ с остальными скриптами (проверено по уникальным строкам).
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

# ============================== hive_client.py ============================ #
# Хвост комментария (история версий) НЕ трогаем — правим только номер + метку.
VER_ANCHOR = r'''APP_VERSION = "0.9.17"  #'''

VER_REPL = (
    'APP_VERSION = "0.9.18"  # 0.9.18 (HTQ a2b42ef8, senior alfa): '
    'P-INT (интеграции из БД + integration_call) + P-VIS (browser/desktop в UI) + '
    'P-MCP (вкладка «MCP») + P-SKILLS-DIR (каталог навыков + «Инициализация») + '
    'P-CFG-DUMP(b) (config.json = резервная копия)  #'
)

# ============================== ui/index.html ============================= #
# Метка версии в brand-строке шапки (единственное вхождение <span class="brand">).
HTML_ANCHOR = r'''      <span class="brand">hive</span>
'''

HTML_REPL = r'''      <span class="brand">hive <span id="hive-ver" class="hint">v0.9.18</span></span>
'''

# =============================== ui/agent.js ============================== #
# Прогрессивное уточнение метки из бэкенда + вызов из инициализации вкладки.
JS_FUNC_ANCHOR = r'''  function renderWorkdirs() {
'''

JS_FUNC_REPL = r'''  // 0.9.18 (HTQ a2b42ef8): метка версии. Статик в index.html («v0.9.18») верен
  // всегда; если бэкенд отдаёт app_version() — уточняем по APP_VERSION (один
  // источник истины), при отсутствии метода/ошибке молча оставляем статик.
  function renderAppVersion() {
    const el = $("hive-ver");
    if (!el) return;
    const fn = api().app_version;
    if (!fn) return;
    try {
      fn().then((r) => {
        if (r && r.ok && r.version) el.textContent = "v" + r.version;
      }).catch(() => { /* статик остаётся */ });
    } catch (e) { /* статик остаётся */ }
  }

  function renderWorkdirs() {
'''

JS_CALL_ANCHOR = r'''    loadTools();
    loadPolicyPanel();
    refreshModels();
'''

JS_CALL_REPL = JS_CALL_ANCHOR + (
    "    renderAppVersion();   // 0.9.18: метка версии из APP_VERSION (молча, если нет)\n"
)

# =============================== agent_tab.py ============================= #
AT_FUNC_ANCHOR = r'''def _js_skills_dir_open(self):
    """0.9.17 P6-бэк: открыть каталог навыков в проводнике ОС."""
'''

AT_FUNC_REPL = r'''def _js_app_version(self):
    """0.9.18 (HTQ a2b42ef8): APP_VERSION из модуля клиента (для метки в UI).

    _client_module() — тот же резолвер, что чинил mёртвые кнопки в 0.3.2
    (f89fbdcb): в PyInstaller-ONEFILE главный скрипт живёт как '__main__'.
    """
    try:
        mod = _client_module()
        v = str(getattr(mod, "APP_VERSION", "") or "") if mod is not None else ""
        if not v:
            return {"ok": False, "error": "клиент не найден (APP_VERSION недоступен)"}
        return {"ok": True, "version": v, "name": str(getattr(mod, "APP_NAME", "") or "")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_skills_dir_open(self):
    """0.9.17 P6-бэк: открыть каталог навыков в проводнике ОС."""
'''

# Якорь — оригинальная строка реестра, её НЕ трогает ни один скрипт 0.9.18.
AT_REG_ANCHOR = r'''    "settings_repair": _js_settings_repair,
'''

AT_REG_REPL = r'''    "settings_repair": _js_settings_repair,
    "app_version": _js_app_version,          # 0.9.18: метка версии в UI
'''

HUNKS = [
    (os.path.join("hive_client.py"), VER_ANCHOR, VER_REPL),
    (os.path.join("ui", "index.html"), HTML_ANCHOR, HTML_REPL),
    (os.path.join("ui", "agent.js"), JS_FUNC_ANCHOR, JS_FUNC_REPL),
    (os.path.join("ui", "agent.js"), JS_CALL_ANCHOR, JS_CALL_REPL),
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
        description="0.9.18: APP_VERSION + метки версии в UI (fail-closed apply)")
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
        print("DRY OK VER: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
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
    print("OK VER applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

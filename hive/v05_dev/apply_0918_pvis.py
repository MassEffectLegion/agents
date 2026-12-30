# -*- coding: utf-8 -*-
"""apply_0918_pvis.py — 0.9.18 P-VIS: видимость browser/desktop в UI.

ТЗ 0.9.18 P-VIS (мастер 40e8a200_0918_apply_master.md, раздел P-VIS):
  * v05_dev/kg_settings.py — get_view(): новая секция `plugins_status`
    {browser: {cdp_running, attach_port, allow_attach, allow_launch, mode},
     desktop: {available, vision_model}}.
    ТИХАЯ неудача -> {} (паттерн mcp_servers: try/except, экран жив).
    Anchor — блок mcp_servers (L283-289), НЕ пересекается с P-INT
    (P-INT трогает INTEGRATIONS L72 + integ-цикл L256 + set_integration L740).
  * ui/index.html — раздел «Расширения: браузер и рабочий стол» рядом с
    #set-mcp-servers (L487-490) + подсказка «человек запускает браузер с
    --remote-debugging-port — агент подключится».
  * ui/agent.js — renderPluginsStatus() + вызов из renderSettingsView()
    (рядом с renderMcpServers).

УЖЕ ЕСТЬ в 0.9.17 (не переписывается, только читается для контекста):
  plugins/hive_plugin_browser.py (browser_status L391, browser_attach L420,
  browser_launch L433), plugins/hive_plugin_desktop.py (screen_capture,
  vision_describe, vision_locate, ui_click).

ФАКТЫ, СВЕРЕННЫЕ ПО КОДУ 0.9.17 (не догадки):
  * browser-плагин читает секцию config.json `browser` (_sec(ctx) -> c["browser"]):
    attach_port (default 9222), allow_attach, allow_launch, allowed_hosts, ...
  * desktop-плагин секции конфига НЕ имеет: доступность = os.name == "nt"
    (все инструменты начинаются с `if not _IS_WIN: return _err("только Windows")`).
  * vision-модель desktop берёт из ВЕРХНЕГО ключа config.json `vision_model`
    (+ vision_fallbacks), см. _vision_models(ctx) в hive_plugin_desktop.py.

Семантика (эталон v05_dev/apply_c3_p3_v0917.py):
  bytes -> детект EOL (CRLF/LF) -> LF-норм -> fail-closed: ВСЕ якоря РОВНО 1
  (count != 1 -> print FAIL + return 2, файл НЕ тронут) -> replace -> возврат
  EOL -> .tmp -> os.replace. Печать: OK <file> <n> hunk(s) applied (EOL=...).

Запуск:
  python apply_0918_pvis.py --dry-run
  python apply_0918_pvis.py [путь_к_дереву]        # default 5ed01204_0917_work
Порядок прогона 0.9.18: pint -> pvis -> pmcp -> pskills -> pcfg -> ver.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

# ============================ kg_settings.py ============================== #
# Hunk 1: вычисление plugins_status рядом с mcp_servers (тихая неудача -> {}).
KG_CALC_ANCHOR = (
    "        try:\n"
    "            from hive_agent.mcp import bridge as _mb\n"
    "            mcp_servers = _mb.servers_view()\n"
    "        except Exception:  # noqa: BLE001\n"
    "            mcp_servers = []\n"
)
KG_CALC_REPL = KG_CALC_ANCHOR + (
    "        # 0.9.18 P-VIS: видимость подключаемых библиотек (браузер/рабочий стол).\n"
    "        # Паттерн mcp_servers выше: ЛЮБАЯ ошибка -> пустая секция, экран жив.\n"
    "        # Порт CDP проверяем коротким connect (0.3 c) — это и есть «подключён».\n"
    "        plugins_status = {}\n"
    "        try:\n"
    "            _bcfg = _get_path(cfg, \"browser\", {}) or {}\n"
    "            if not isinstance(_bcfg, dict):\n"
    "                _bcfg = {}\n"
    "            try:\n"
    "                _bport = int(_bcfg.get(\"attach_port\") or 9222)\n"
    "            except (TypeError, ValueError):\n"
    "                _bport = 9222\n"
    "            _bup = False\n"
    "            try:\n"
    "                import socket as _sock\n"
    "                _s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)\n"
    "                _s.settimeout(0.3)\n"
    "                _bup = (_s.connect_ex((\"127.0.0.1\", _bport)) == 0)\n"
    "                _s.close()\n"
    "            except Exception:  # noqa: BLE001\n"
    "                _bup = False\n"
    "            plugins_status = {\n"
    "                \"browser\": {\n"
    "                    \"cdp_running\": bool(_bup),\n"
    "                    \"attach_port\": _bport,\n"
    "                    \"allow_attach\": bool(_bcfg.get(\"allow_attach\", True)),\n"
    "                    \"allow_launch\": bool(_bcfg.get(\"allow_launch\", True)),\n"
    "                    \"mode\": \"attach\" if _bup else \"\",\n"
    "                },\n"
    "                \"desktop\": {\n"
    "                    # desktop-плагин секции конфига не имеет: доступен на Windows\n"
    "                    \"available\": (os.name == \"nt\"),\n"
    "                    \"vision_model\": str(_get_path(cfg, \"vision_model\", \"\") or \"\"),\n"
    "                },\n"
    "            }\n"
    "        except Exception:  # noqa: BLE001\n"
    "            plugins_status = {}\n"
)

# Hunk 2: ключ в возвращаемом dict get_view().
KG_RET_ANCHOR = (
    "            \"mcp_servers\": mcp_servers,\n"
    "            \"skill\": skill,\n"
)
KG_RET_REPL = (
    "            \"mcp_servers\": mcp_servers,\n"
    "            # 0.9.18 P-VIS: браузер/рабочий стол (тихая неудача -> {})\n"
    "            \"plugins_status\": plugins_status,\n"
    "            \"skill\": skill,\n"
)

# ============================== ui/index.html ============================= #
# Раздел «Расширения» рядом с #set-mcp-servers (anchor — хвост блока MCP).
HTML_ANCHOR = (
    "              <div id=\"set-mcp-servers\"></div>\n"
    "            </section></details>\n"
)
HTML_REPL = HTML_ANCHOR + (
    "            <!-- 0.9.18 P-VIS: видимость подключаемых библиотек plugins/ (браузер по CDP,\n"
    "                 «глаза и руки» рабочего стола). Данные — settings_view().plugins_status. -->\n"
    "            <details class=\"settings-acc\"><summary>Расширения: браузер и рабочий стол</summary><section class=\"settings-sec\">\n"
    "              <h3>Расширения: браузер и рабочий стол <span class=\"hint\">0.9.18 P-VIS: подключаемые библиотеки plugins/ (браузер по CDP, «глаза и руки» рабочего стола)</span></h3>\n"
    "              <div id=\"set-plugins-status\"></div>\n"
    "              <div class=\"hint\">Человек запускает браузер с <code>--remote-debugging-port=9222</code> — агент подключится к его сессии (2FA агенту не нужен).</div>\n"
    "            </section></details>\n"
)

# =============================== ui/agent.js ============================== #
# Hunk 1: функция renderPluginsStatus (вставка перед блоком renderMcpServers).
JS_FUNC_ANCHOR = (
    "  // 0.9.3 (47aa6c4c): экран расширений MCP — единый реестр (без отдельной вкладки).\n"
)
JS_FUNC_REPL = (
    "  // 0.9.18 P-VIS: видимость подключаемых библиотек (браузер/рабочий стол).\n"
    "  // Данные — settings_view().plugins_status (kg_settings.get_view, тихая неудача -> {}).\n"
    "  function renderPluginsStatus(ps) {\n"
    "    const box = $(\"set-plugins-status\");\n"
    "    if (!box) return;\n"
    "    box.innerHTML = \"\";\n"
    "    if (!ps || (!ps.browser && !ps.desktop)) {\n"
    "      box.innerHTML = '<span class=\"hint\">статус расширений недоступен (секция plugins_status пуста)</span>';\n"
    "      return;\n"
    "    }\n"
    "    const b = ps.browser || {};\n"
    "    const d = ps.desktop || {};\n"
    "    const row = document.createElement(\"div\");\n"
    "    row.className = \"set-integ-row\";\n"
    "    row.innerHTML =\n"
    "      \"<h4>Браузер <span class='hint'>\" +\n"
    "      (b.cdp_running\n"
    "        ? (\"подключён (CDP на 127.0.0.1:\" + esc(String(b.attach_port || \"\")) + \")\")\n"
    "        : \"не запущен\") +\n"
    "      (b.mode ? \" · режим: \" + esc(b.mode) : \"\") + \"</span></h4>\" +\n"
    "      \"<div class='hint'>attach: \" + (b.allow_attach ? \"разрешён\" : \"запрещён\") +\n"
    "      \" · launch: \" + (b.allow_launch ? \"разрешён\" : \"запрещён\") +\n"
    "      \" · человек запускает браузер с --remote-debugging-port — агент подключится</div>\" +\n"
    "      \"<h4>Рабочий стол <span class='hint'>\" +\n"
    "      (d.available ? \"доступен\" : \"недоступен\") +\n"
    "      (d.vision_model ? \" · vision: \" + esc(d.vision_model)\n"
    "                      : \" · vision-модель не задана\") +\n"
    "      \"</span></h4>\";\n"
    "    box.appendChild(row);\n"
    "  }\n"
    "\n"
) + JS_FUNC_ANCHOR

# Hunk 2: вызов из renderSettingsView (рядом с renderMcpServers).
JS_CALL_ANCHOR = (
    "    renderMcpServers(v.mcp_servers || []);   // 0.9.3 (47aa6c4c): экран расширений\n"
)
JS_CALL_REPL = JS_CALL_ANCHOR + (
    "    renderPluginsStatus(v.plugins_status || {});   // 0.9.18 P-VIS: браузер/рабочий стол\n"
)

HUNKS = [
    (os.path.join("v05_dev", "kg_settings.py"), KG_CALC_ANCHOR, KG_CALC_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_RET_ANCHOR, KG_RET_REPL),
    (os.path.join("ui", "index.html"), HTML_ANCHOR, HTML_REPL),
    (os.path.join("ui", "agent.js"), JS_FUNC_ANCHOR, JS_FUNC_REPL),
    (os.path.join("ui", "agent.js"), JS_CALL_ANCHOR, JS_CALL_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.18 P-VIS: видимость browser/desktop в UI (fail-closed apply)")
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
        print("DRY OK P-VIS: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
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
    print("OK P-VIS applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

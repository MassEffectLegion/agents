# -*- coding: utf-8 -*-
"""apply_0918_pcfg.py — 0.9.18 P-CFG-DUMP, вариант (b) [РЕКОМЕНДУЕТСЯ, молчание=(b)].

ТЗ 0.9.18 P-CFG-DUMP (мастер 40e8a200_0918_apply_master.md, раздел P-CFG-DUMP):
  Механизм уже есть: settings_store.save_config_dict(cfg_path, nested, db_path,
  dump=True) L524 — параметр dump существует; секреты в дампе шифруются DPAPI
  (is_secret_key L83 + _protect), app_settings = источник правды.
  (b) = 1) обычные «Сохранить» пишут БД БЕЗ авторазворота config.json (dump=False);
         2) новый JsApi save_backup() -> защищённый dump config.json из БД;
         3) UI: кнопка «Сохранить резервную копию» + подпись, что config.json —
            резервная копия, а не то, что читает агент.

ЕСЛИ ЧЕЛОВЕК ВЫБЕРЕТ (a): удалить хунки #1/#2/#3 (оставить dump=True как в 0.9.17)
  и оставить только подпись в UI (ханк #6 без кнопки) — альтернативные ханки.
ЕСЛИ (c): dump=False везде БЕЗ save_backup (ханки #1,#2,#4,#5 убрать; остаётся
  #3 + подпись) — откат только через экспорт app_settings.

RISK-1 (обязательно к проверке senior'ом, см. FINAL.md):
  В 0.9.17 at-rest защита config.json держится ИМЕННО на dump=True: kg_settings
  .save() пишет config.json с ОТКРЫТЫМИ паролями, а save_config_dict(dump=True)
  тут же перетирает его DPAPI-шифром. Если просто поставить dump=False — секреты
  останутся в config.json открытыми (регрессия P0-2 0.9.15.1). Поэтому в (b)
  добавлен ханк #3: после сохранения в БД config.json пересобирается в
  ЗАЩИЩЁННОЕ зеркало из app_settings (_cfg_protect_dump, те же хелперы
  settings_store.flatten/_protect/unflatten — свой шифр НЕ изобретаем).

ФАКТЫ, СВЕРЕННЫЕ ПО КОДУ 0.9.17:
  * agent_tab.py::_js_settings_save (L~2095-2131): svc.save() -> затем
    settings_store.save_config_dict(config_path, svc.cfg, db) БЕЗ dump= (default True).
  * save_config_dict (settings_store L524): dump-ветка = flatten -> _protect ->
    unflatten -> json.dump(.tmp) -> os.replace.
  * effective_config(cfg_path) -> dict|None (None = БД-слоя нет = читаем config.json).

Семантика (эталон v05_dev/apply_c3_p3_v0917.py, он же в apply_0918_pvis.py):
  bytes -> детект EOL -> LF-норм -> fail-closed: ВСЕ якоря РОВНО 1 (count != 1 ->
  print FAIL + return 2, файл НЕ тронут) -> replace -> возврат EOL -> .tmp ->
  os.replace.

Запуск:
  python apply_0918_pcfg.py --dry-run
  python apply_0918_pcfg.py [путь_к_дереву]        # default 5ed01204_0917_work
Порядок прогона 0.9.18: pint -> pvis -> pmcp -> pskills -> pcfg -> ver.
ЯКОРЯ НЕ ПЕРЕКРЫВАЮТСЯ с pint/pvis/pmcp/pskills (проверено по уникальным строкам).
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

# =============================== agent_tab.py ============================= #
# Hunk 1: обычный «Сохранить» = только БД (dump=False), комментарий правим тоже.
AT_DUMP_ANCHOR = r'''        # роняет save (config.json уже сохранён — прежнее поведение). DUMP остаётся
        # (save_config_dict сам пишет config.json поверх — idempotent, DPAPI-секреты
        # не шифруются повторно: is_protected check).
'''

AT_DUMP_REPL = r'''        # роняет save (config.json уже сохранён — прежнее поведение).
        # 0.9.18 P-CFG-DUMP (b): DUMP выключён — app_settings есть источник правды,
        # а config.json = резервная копия, которую человек делает ЯВНО кнопкой
        # «Сохранить резервную копию» (save_backup). Защищённое зеркало на месте
        # поддерживает ханк #2 (_cfg_protect_dump) — см. RISK-1 в FINAL.md.
'''

AT_CALL_ANCHOR = r'''                _r917 = _ss917.save_config_dict(str(res.get("config_path") or ""),
                                                dict(svc.cfg or {}), _db917 or None)
'''

AT_CALL_REPL = r'''                _r917 = _ss917.save_config_dict(str(res.get("config_path") or ""),
                                                dict(svc.cfg or {}), _db917 or None,
                                                dump=False)
'''

# Hunk 2: после сохранения в БД — защищённое зеркало config.json (RISK-1 митигация).
AT_TAIL_ANCHOR = r'''        return {"ok": True, "saved": bool(res.get("saved")),
                "keys": res.get("keys", []), "reason": res.get("reason", ""),
                "config_path": res.get("config_path", ""),
                "restart_required": _restart_required_keys(res.get("keys"))}
'''

AT_TAIL_REPL = r'''        # 0.9.18 P-CFG-DUMP (b): dump=False -> kg_settings.save() оставил в
        # config.json ОТКРЫТЫЕ пароли; пересобираем его защищённым зеркалом из
        # app_settings (DPAPI теми же хелперами settings_store, БД НЕ трогаем).
        try:
            _bp = _cfg_protect_dump(str(res.get("config_path") or ""))
            self.svc.log("cfg mirror: ok=%s protected=%s %s"
                         % (_bp.get("ok"), _bp.get("protected"), _bp.get("error") or ""))
        except Exception as _be:  # noqa: BLE001
            try:
                self.svc.log("cfg mirror: SKIP %s: %s" % (type(_be).__name__, _be))
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "saved": bool(res.get("saved")),
                "keys": res.get("keys", []), "reason": res.get("reason", ""),
                "config_path": res.get("config_path", ""),
                "restart_required": _restart_required_keys(res.get("keys"))}
'''

# Hunk 3: новые функции — _cfg_protect_dump + JsApi save_backup.
AT_FUNC_ANCHOR = r'''def _js_skills_dir_open(self):
    """0.9.17 P6-бэк: открыть каталог навыков в проводнике ОС."""
'''

AT_FUNC_REPL = r'''# --------------------------------------------------------------------------- #
# 0.9.18 P-CFG-DUMP (b) (HTQ a2b42ef8): config.json = РЕЗЕРВНАЯ КОПИЯ.
# Источник правды — app_settings (0.9.17 P1). Обычное «Сохранить» пишет БД;
# явная кнопка делает защищённый dump config.json из БД.
# --------------------------------------------------------------------------- #
def _cfg_protect_dump(cfg_path: str) -> dict:
    """Защищённое зеркало config.json из app_settings (app_settings НЕ трогаем).

    Повторяет dump-ветку settings_store.save_config_dict (L524) дословно —
    flatten -> _protect (DPAPI по is_secret_key) -> unflatten -> .tmp ->
    os.replace, — но БЕЗа записи в БД. Свой шифр НЕ изобретаем.
    """
    info = {"ok": False, "path": str(cfg_path or ""), "protected": 0, "error": ""}
    try:
        import json as _json
        if not cfg_path:
            info["error"] = "no_cfg_path"
            return info
        from hive_agent import settings_store as _ss
        eff = _ss.effective_config(str(cfg_path))
        if not isinstance(eff, dict) or not eff:
            info["error"] = "no_db_layer"      # БД-слоя нет = прежний config.json жив
            return info
        safe = {}
        n = 0
        for k, v in _ss.flatten(eff).items():
            p = _ss._protect(k, v)
            if p != v:
                n += 1
            safe[k] = p
        tmp = str(cfg_path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(_ss.unflatten(safe), f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(cfg_path))
        info.update({"ok": True, "protected": n})
        return info
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        return info


def _js_save_backup(self):
    """0.9.18 P-CFG-DUMP (b): ЯВНАЯ резервная копия config.json из БД (DPAPI)."""
    try:
        svc05 = _v05_settings_svc(self)
        cfg_path = str(getattr(svc05, "config_path", "") or "")
        if not cfg_path:
            return {"ok": False, "error": "config_path неизвестен (v05_dev не найден?)"}
        r = _cfg_protect_dump(cfg_path)
        try:
            self.svc.log("save_backup: ok=%s protected=%s %s"
                         % (r.get("ok"), r.get("protected"), r.get("error") or ""))
        except Exception:  # noqa: BLE001
            pass
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error", "dump не выполнен"),
                    "config_path": cfg_path}
        return {"ok": True, "config_path": cfg_path, "protected": r.get("protected"),
                "note": "app_settings — источник правды; config.json = резервная копия"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_skills_dir_open(self):
    """0.9.17 P6-бэк: открыть каталог навыков в проводнике ОС."""
'''

# Hunk 4: регистрация JsApi (якорь не пересекается с pint/pskills).
AT_REG_ANCHOR = r'''    "skill_create_example": _js_skill_create_example,
'''

AT_REG_REPL = r'''    "skill_create_example": _js_skill_create_example,
    # 0.9.18 P-CFG-DUMP (b): явная резервная копия config.json из app_settings
    "save_backup": _js_save_backup,
'''

# ============================== ui/index.html ============================= #
# Hunk 5: кнопка «Сохранить резервную копию» + подпись о назначении config.json.
HTML_ANCHOR = r'''          <button id="set-repair" class="btn-ghost" type="button">Починить config.json</button>
          <span id="set-status" class="hint"></span>
'''

HTML_REPL = r'''          <button id="set-repair" class="btn-ghost" type="button">Починить config.json</button>
          <!-- 0.9.18 P-CFG-DUMP (b): config.json = РЕЗЕРВНАЯ КОПИЯ (не то, что
               читает агент: источник правды — app_settings, 0.9.17 P1).
               Кнопка делает защищённый (DPAPI) dump настроек из БД в config.json. -->
          <button id="set-backup" class="btn-ghost" type="button"
                  title="Выгрузить действующие настройки из БД в config.json (секреты — DPAPI)">💾 Сохранить резервную копию</button>
          <span id="set-cfg-note" class="hint">config.json — резервная копия, агент читает БД настроек</span>
          <span id="set-status" class="hint"></span>
'''

# =============================== ui/agent.js ============================== #
# Hunk 6: configBackup() + идемпотентная привязка кнопки.
JS_FUNC_ANCHOR = r'''  function setSettingsStatus(msg, isErr) {
'''

JS_FUNC_REPL = r'''  // 0.9.18 P-CFG-DUMP (b): явная резервная копия config.json из app_settings.
  function configBackup() {
    const btn = $("set-backup");
    if (btn) btn.disabled = true;
    setSettingsStatus("готовлю резервную копию config.json…");
    const fn = api().save_backup;
    if (!fn) {
      setSettingsStatus("save_backup: метод ещё не добавлен бэкендом (0.9.18 P-CFG-DUMP)", true);
      if (btn) btn.disabled = false;
      return;
    }
    fn().then((r) => {
      if (btn) btn.disabled = false;
      if (!r || !r.ok) { setSettingsStatus((r && r.error) || "не сохранено", true); return; }
      setSettingsStatus("✓ резервная копия: " + (r.config_path || "") +
        " (защищено секретов: " + (r.protected || 0) + ")");
    }).catch((e) => {
      if (btn) btn.disabled = false;
      setSettingsStatus("save_backup: " + e, true);
    });
  }

  function bindConfigBackup() {
    if (window.__hiveCfgBackupBound) return;
    const btn = $("set-backup");
    if (!btn) return;
    window.__hiveCfgBackupBound = true;
    btn.addEventListener("click", () => configBackup());
  }

  function setSettingsStatus(msg, isErr) {
'''

# Hunk 7: привязка при отрисовке экрана настроек (якорь общий с P-VIS, не меняется).
JS_CALL_ANCHOR = r'''    renderMcpServers(v.mcp_servers || []);   // 0.9.3 (47aa6c4c): экран расширений
'''

JS_CALL_REPL = JS_CALL_ANCHOR + (
    "    bindConfigBackup();   // 0.9.18 P-CFG-DUMP (b): кнопка «Сохранить резервную копию»\n"
)

HUNKS = [
    (os.path.join("agent_tab.py"), AT_DUMP_ANCHOR, AT_DUMP_REPL),
    (os.path.join("agent_tab.py"), AT_CALL_ANCHOR, AT_CALL_REPL),
    (os.path.join("agent_tab.py"), AT_TAIL_ANCHOR, AT_TAIL_REPL),
    (os.path.join("agent_tab.py"), AT_FUNC_ANCHOR, AT_FUNC_REPL),
    (os.path.join("agent_tab.py"), AT_REG_ANCHOR, AT_REG_REPL),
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
        description="0.9.18 P-CFG-DUMP (b): config.json = резервная копия (fail-closed apply)")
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
        print("DRY OK P-CFG-DUMP(b): %d hunk(s) в %d файл(ах), запись НЕ выполнена"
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
    print("OK P-CFG-DUMP(b) applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

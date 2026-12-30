# -*- coding: utf-8 -*-
r"""apply_c2_p1save_v0917.py — HIVE 0.9.17, ЦИКЛ-2 остаток P1 (SENIOR-СКРИПТ, alfa rest#20):
запись настроек из UI (settings_save) -> app_settings (БД), а не только config.json.

ПРОБЛЕМА (остаток P1 из отчёта dsf4 + 0917_final.md §3):
  _js_settings_save (agent_tab.py) вызывает svc.save() -> config.json (DISK).
  Но load_config (после apply_c2_p1) читает app_settings (БД) как ИСТОЧНИК ПРАВДЫ.
  => изменения из UI НЕ попадают в БД, hot-reload их не видит, после рестарта
  exe читает старую БД — замечание человека №1 (настройки в БД + без перезапуска)
  не закрыто на 100%.

ФИКС (1 хунк, agent_tab.py, EOL=CRLF):
  после svc.save() — best-effort: settings_store.save_config_dict(cfg_path, svc.cfg, db_path)
  (БД = правда, DUMP config.json остаётся — совместим с DPAPI at-rest api_core 0.9.15.1:
   _protect в settings_store не шифрует повторно — is_protected check).
  Ошибка БД НЕ роняет save (config.json уже сохранён — прежнее поведение).

Семантика: fail-closed (якорь count==1 до записи), EOL-агностика (эталон
apply_crlf_batch_v0917.py), запись .tmp -> os.replace, печать OK. Идемпотентность:
повторный запуск -> anchor не найден -> exit 2 (скрипт уже применён).

Запуск: python apply_c2_p1save_v0917.py [ROOT]
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

AT = "agent_tab.py"

ANCHOR = '''    try:
        svc = _v05_settings_svc(self)
        res = svc.save()
        self.svc.cfg = dict(svc.cfg or {})
        _v05_cache(self).pop("settings", None)   # перечитать view со свежего файла
        self.svc.log("settings save: %s" % (res.get("keys") or res.get("reason", "")))
        return {"ok": True, "saved": bool(res.get("saved")),
                "keys": res.get("keys", []), "reason": res.get("reason", ""),
                "config_path": res.get("config_path", ""),
                "restart_required": _restart_required_keys(res.get("keys"))}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
'''

REPL = '''    try:
        svc = _v05_settings_svc(self)
        res = svc.save()
        self.svc.cfg = dict(svc.cfg or {})
        _v05_cache(self).pop("settings", None)   # перечитать view со свежего файла
        self.svc.log("settings save: %s" % (res.get("keys") or res.get("reason", "")))
        # 0.9.17 P1-остаток (senior alfa rest#20): БД app_settings — источник правды
        # (load_config -> settings_store.effective_config). svc.save() выше пишет только
        # config.json (disk) -> без этой синхронизации правки из UI не попали бы в БД
        # и hot-reload/рестарт видели бы старые значения. best-effort: ошибка БД не
        # роняет save (config.json уже сохранён — прежнее поведение). DUMP остаётся
        # (save_config_dict сам пишет config.json поверх — idempotent, DPAPI-секреты
        # не шифруются повторно: is_protected check).
        if res.get("saved"):
            try:
                from hive_agent import settings_store as _ss917
                _db917 = ""
                try:
                    _ac917 = AgentConfig.from_dict(
                        dict(svc.cfg or {}, api_base=(svc.cfg or {}).get("api_url"),
                             api_token=(svc.cfg or {}).get("token", "")))
                    _db917 = str(self._db_path(_ac917) or "")
                except Exception:
                    _db917 = ""
                _r917 = _ss917.save_config_dict(str(res.get("config_path") or ""),
                                                dict(svc.cfg or {}), _db917 or None)
                self.svc.log("settings save -> app_settings: ok=%s written=%s deleted=%s %s"
                             % (_r917.get("ok"), _r917.get("written"), _r917.get("deleted"),
                                _r917.get("error") or ""))
            except Exception as _e917:  # noqa: BLE001
                self.svc.log("settings save -> app_settings: SKIP %s: %s"
                             % (type(_e917).__name__, _e917))
        return {"ok": True, "saved": bool(res.get("saved")),
                "keys": res.get("keys", []), "reason": res.get("reason", ""),
                "config_path": res.get("config_path", ""),
                "restart_required": _restart_required_keys(res.get("keys"))}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
'''

HUNKS = [(AT, ANCHOR, REPL)]


def _die(code, msg):
    sys.stderr.write("FAIL: %s\n" % msg)
    sys.exit(code)


def _read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    text = raw.decode("utf-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, eol


def _write_text(path, text, eol):
    if eol != "\n":
        text = text.replace("\n", eol)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(text.encode("utf-8"))
    os.replace(tmp, path)


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        _die(2, "ROOT не найден: %s" % root)

    texts, eols, counts = {}, {}, {}
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            _die(2, "файл не найден: %s" % path)
        texts[rel], eols[rel] = _read_text(path)
        counts[rel] = 0
        n = texts[rel].count(anchor)
        if n != 1:
            _die(2, "anchor в %s встречается %d раз (нужно ровно 1)" % (rel, n))
        texts[rel] = texts[rel].replace(anchor, repl, 1)
        counts[rel] += 1

    for rel, new in texts.items():
        _write_text(os.path.join(root, rel), new, eols[rel])
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel, counts[rel], "CRLF" if eols[rel] == "\r\n" else "LF"))

    js = texts[AT]
    for needle in ("settings_store as _ss917", "save_config_dict", "app_settings: ok="):
        if needle not in js:
            _die(3, "в agent_tab.py нет %s" % needle)
    print("OK P1-save applied: %d hunk(s)" % len(HUNKS))


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""test_settings_db_v0917.py — 0.9.17 P1: настройки в SQLite (app_settings).

Проверяет (без вывода секретов — только длины/маски):
  T1 миграция config.json -> app_settings: значения пользователя СОХРАНЕНЫ
     (agent.max_tokens=2048, ui.theme, mcp.*), флаг schema_meta['migrated_v0917']=1;
  T2 идемпотентность: повторная миграция ничего не дублирует и не затирает
     (в т.ч. изменённое в БД значение НЕ откатывается к config.json);
  T3 DPAPI round-trip: секрет шифруется в БД (dpapi_v1:...), читается обратно
     ровно тем же значением; в выводе секрета НЕТ;
  T4 effective_config: после миграции config.json НЕ читается (правка файла не
     влияет), источник правды — app_settings;
  T5 hot-reload: внешний UPDATE app_settings (без updated_at) -> живой cfg
     (agent_loop._LIVE_LOOPS) видит новое значение <= 3 c;
  T6 save_config_dict: пишет app_settings + DUMP config.json (секрет в дампе
     зашифрован), удалённые ключи исчезают из БД.

Запуск: python v05_dev/test_settings_db_v0917.py   (из корня рабочего дерева)
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from hive_agent import settings_store as ss          # noqa: E402
from hive_agent import dpapi                         # noqa: E402
from hive_agent.config import AgentConfig            # noqa: E402

SECRET = "sk-test-SECRET-value-0001"
FAILS = []


def check(name, cond, extra=""):
    if cond:
        print("PASS %s %s" % (name, extra))
    else:
        print("FAIL %s %s" % (name, extra))
        FAILS.append(name)


def _mk_db(path):
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE IF NOT EXISTS app_settings ("
        " key TEXT PRIMARY KEY, value TEXT NOT NULL,"
        " kind TEXT NOT NULL DEFAULT 'general'"
        "   CHECK (kind IN ('general','model','path','ui','limit')),"
        " updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')));"
        "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY,"
        " value TEXT NOT NULL DEFAULT '');")
    con.commit()
    con.close()


def main():
    tmp = tempfile.mkdtemp(prefix="hive_p1_")
    cfg_path = os.path.join(tmp, "config.json")
    db_path = os.path.join(tmp, "hive.db")
    _mk_db(db_path)

    cfg = {
        "api_url": "https://api.aihive.dfcloud.ru/v1",
        "token": SECRET,
        "chat_model": "qwen3.8-flash-df",
        "ui": {"theme": "dark", "font_scale": 1.1},
        "agent": {"max_tokens": 2048, "max_steps": 30, "task_mode": "longlive",
                  "workdirs": ["E:\\work"]},
        "mcp": {"servers": {"s1": {"url": "http://127.0.0.1:9000"}}},
        "db": {"path": "hive.db"},
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    # ---------------- T1: миграция ----------------
    store = ss.SettingsStore(db_path)
    r1 = ss.migrate_from_config_json(cfg_path, store)
    check("T1.migrated", r1.get("migrated") is True, str(r1.get("reason")))
    check("T1.flag", store.meta_get(ss.MIGRATION_FLAG) == "1")
    check("T1.max_tokens_kept", store.get("agent.max_tokens") == 2048,
          "value=%r" % (store.get("agent.max_tokens"),))
    check("T1.theme", store.get("ui.theme") == "dark")
    check("T1.mcp_nested", store.get("mcp.servers.s1.url") == "http://127.0.0.1:9000")
    check("T1.kind_limit", ss.classify_kind("agent.max_tokens") == "limit")
    check("T1.kind_ui", ss.classify_kind("ui.theme") == "ui")
    check("T1.secret_key", ss.is_secret_key("token") and ss.is_secret_key("api_token")
          and not ss.is_secret_key("agent.max_tokens"))
    n_after_first = store.count()

    # ---------------- T2: идемпотентность ----------------
    store.set("agent.max_tokens", 4096)          # человек поменял значение в БД
    r2 = ss.migrate_from_config_json(cfg_path, store)
    check("T2.no_second_migration", r2.get("migrated") is False,
          str(r2.get("reason")))
    check("T2.count_same", store.count() == n_after_first,
          "%d vs %d" % (store.count(), n_after_first))
    check("T2.db_value_not_overwritten", store.get("agent.max_tokens") == 4096,
          "value=%r" % (store.get("agent.max_tokens"),))

    # ---------------- T3: DPAPI round-trip ----------------
    raw = store._con.execute(
        "SELECT value FROM app_settings WHERE key='token'").fetchone()["value"]
    raw_v = json.loads(raw)
    if dpapi.is_available():
        check("T3.encrypted_at_rest", dpapi.is_protected(raw_v),
              "prefix=%s" % (str(raw_v)[:10],))
    else:
        print("SKIP T3.encrypted_at_rest (DPAPI недоступен на этой ОС — plaintext fallback)")
    got = store.get("token")
    check("T3.roundtrip", got == SECRET, "len=%d" % len(got or ""))
    check("T3.no_secret_in_output", SECRET not in json.dumps(
        {"len": len(got or "")}), "секрет не печатается")
    store.set("token", SECRET)                   # повторная запись — идемпотентна
    check("T3.rewrite_ok", store.get("token") == SECRET)

    # ---------------- T4: config.json больше НЕ читается ----------------
    cfg2 = dict(cfg)
    cfg2["agent"] = dict(cfg["agent"])
    cfg2["agent"]["max_tokens"] = 999999
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg2, f, ensure_ascii=False, indent=2)
    eff = ss.effective_config(cfg_path)
    check("T4.db_is_source_of_truth", bool(eff) and
          eff.get("agent", {}).get("max_tokens") == 4096,
          "eff.max_tokens=%r" % (eff or {}).get("agent", {}).get("max_tokens"))
    ac = ss.load_agent_config(cfg_path)
    check("T4.agentconfig_from_db", ac.max_tokens == 4096, "max_tokens=%d" % ac.max_tokens)
    check("T4.agentconfig_token", ac.api_token == SECRET, "len=%d" % len(ac.api_token))

    # ---------------- T5: hot-reload <= 3 c ----------------
    try:
        from hive_agent import agent_loop as al
    except Exception as e:  # noqa: BLE001
        print("SKIP T5 (agent_loop не импортируется: %s)" % e)
        al = None
    if al is not None:
        class _FakeLoop:
            def __init__(self, cfg_obj):
                self.cfg = cfg_obj
                self.schemas = []
                self.callables = {}

        live = _FakeLoop(AgentConfig.from_dict(eff))
        al._LIVE_LOOPS.add(live)
        w = ss.ensure_watcher(cfg_path, db_path, interval=0.5)
        check("T5.watcher_started", bool(w) and w.is_alive())
        # внешний UPDATE: без updated_at (как «чужой» процесс/человек)
        con = sqlite3.connect(db_path)
        con.execute("UPDATE app_settings SET value=? WHERE key='agent.max_tokens'",
                    (json.dumps(8192),))
        con.commit()
        con.close()
        t0 = time.monotonic()
        seen = False
        while time.monotonic() - t0 < 3.0:
            if live.cfg.max_tokens == 8192:
                seen = True
                break
            time.sleep(0.1)
        dt = time.monotonic() - t0
        check("T5.hot_reload_le3s", seen, "dt=%.2fs max_tokens=%r"
              % (dt, live.cfg.max_tokens))
        check("T5.reloads_counted", (w.reloads if w else 0) >= 1,
              "reloads=%s" % (w.reloads if w else None))
        ss.stop_watcher()
        try:
            al._LIVE_LOOPS.discard(live)
        except Exception:  # noqa: BLE001
            pass

    # ---------------- T6: save_config_dict ----------------
    new_cfg = {"api_url": "https://api.aihive.dfcloud.ru/v1", "token": SECRET,
               "agent": {"max_tokens": 500000}, "ui": {"theme": "light"}}
    res = ss.save_config_dict(cfg_path, new_cfg, db_path=db_path)
    check("T6.ok", res.get("ok") is True, str(res.get("error")))
    check("T6.written", res.get("written", 0) >= 3, "written=%s" % res.get("written"))
    check("T6.deleted_stale", res.get("deleted", 0) >= 1, "deleted=%s" % res.get("deleted"))
    check("T6.db_new_value", store.get("agent.max_tokens") == 500000)
    check("T6.stale_key_gone", store.get("mcp.servers.s1.url") is None)
    with open(cfg_path, "r", encoding="utf-8") as f:
        dump = json.load(f)
    check("T6.dump_written", dump.get("agent", {}).get("max_tokens") == 500000)
    dump_tok = dump.get("token")
    if dpapi.is_available():
        check("T6.dump_secret_protected", dpapi.is_protected(dump_tok),
              "prefix=%s" % (str(dump_tok)[:10],))
    check("T6.dump_no_plaintext_secret", dump_tok != SECRET)

    store.close()
    print("---")
    if FAILS:
        print("RESULT: FAIL (%d): %s" % (len(FAILS), ", ".join(FAILS)))
        sys.exit(1)
    print("RESULT: PASS (все проверки P1 пройдены)")


if __name__ == "__main__":
    main()

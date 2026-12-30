# -*- coding: utf-8 -*-
"""rest341: test_ui_bridge.py v2 — автотест UI-моста v0.5.0 (S2/S7).

Импорт agent_tab из собственного дерева (каталог теста) + 8 функций _js_* с фейк-AgentService.
LLM/сеть НЕ нужны. Ожидание: PASS=N FAIL=0.
"""
import json, os, sys, shutil, sqlite3, hashlib, tempfile

ST = os.path.dirname(os.path.abspath(__file__))  # rest25: само-локация (ранее хардкод git_stage key_gemma — нет на 1.33)
sys.path.insert(0, ST)

PASS, FAIL = 0, 0
def chk(label, cond, extra=""):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS %s" % label + (" " + str(extra)[:100] if extra else ""))
    else: FAIL += 1; print("  FAIL %s" % label + (" " + str(extra)[:160] if extra else ""))

import agent_tab
chk("import agent_tab", True)
chk("have_agent", agent_tab.HAVE_AGENT, agent_tab.AGENT_IMPORT_ERROR or "")
for m in ("settings_view", "settings_apply", "settings_save", "settings_repair",
          "tools_pending", "tools_approve", "tools_reject", "tools_revoke"):
    chk("_JS_METHODS[" + m + "]", m in agent_tab._JS_METHODS)

# --- фейк-клиент ---
TMP = tempfile.mkdtemp(prefix="hive_ui_")
CFG = os.path.join(TMP, "config.json")
DB = os.path.join(TMP, "hive.db")
WORKDIR = os.path.join(TMP, "work")
os.makedirs(WORKDIR)
os.makedirs(os.path.join(TMP, "plugins"))
CFG_DATA = {
    "api_url": "https://api.example/v1",
    "token": "sk-SECRET_TOKEN_12345",
    "chat_model": "qwen3.8-flash-df",
    "agent": {"workdirs": [WORKDIR], "max_steps": 30, "max_tokens": 4096,
              "max_cost_rub": 150, "max_minutes": 60},
    "modes": {"active": "mid",
              "slots": {"mid": {"agent_1": "qwen3.8-flash-df",
                                "agent_2": "deepseek-v4.1-flash-df",
                                "worker_1": "glm-5.3-flash-df", "workers": 2}}},
    "jira": {"url": "https://jira.example", "user": "alice", "token": "JIRA-SECRET-TOKEN"},
    "db": {"path": DB},
    "_meta": {"custom_vendor_key": "сохранить-меня"},
}
with open(CFG, "w", encoding="utf-8") as f:
    json.dump(CFG_DATA, f, ensure_ascii=False, indent=2)

class FakeSvc:
    def __init__(self):
        # реальный клиент держит cfg в памяти с момента запуска (load_config),
        # битый файл на диске его не сбивает — поэтому fallback на {} при битом
        try:
            self.cfg = json.load(open(CFG, encoding="utf-8"))
        except Exception:
            self.cfg = {}
        self.cfg_path = CFG
        self.agent = None
        self.logs = []
    def log(self, msg): self.logs.append(msg)
    def list_models(self):
        return {"ok": True, "models": ["qwen3.8-flash-df", "glm-5.3-flash-df",
                                       "deepseek-v4.1-flash-df"], "message": ""}

class FakeAgentService(object):
    def __init__(self):
        self.svc = FakeSvc()
        self._ui_v05 = {}

def make():
    return FakeAgentService()

# ctx tools -> app_root в TMP (чтобы approve копировал в TMP/plugins, не в стейдж!)
_orig_ctx = agent_tab._v05_tools_ctx
agent_tab._v05_tools_ctx = lambda self: {"app_root": TMP, "db_path": DB}

# --- 1) settings_view ---
a = make()
r = agent_tab._js_settings_view(a)
chk("view.ok", r.get("ok"), r.get("error"))
v = r.get("view", {})
chk("view.token_mask_not_empty", bool(v.get("token_mask")), v.get("token_mask"))
chk("view.token_mask_not_secret", "SECRET" not in str(v.get("token_mask", "")), v.get("token_mask"))
chk("view.token_set", v.get("token_set") is True)
chk("view.api_url", v.get("api_url") == "https://api.example/v1")
chk("view.workdirs", v.get("workdirs") == [WORKDIR])
chk("view.modes.active", (v.get("modes") or {}).get("active") == "mid")
chk("view.modes.slots.mid.agent_1",
    ((v.get("modes") or {}).get("slots") or {}).get("mid", {}).get("agent_1") == "qwen3.8-flash-df")
chk("view.models.available", "qwen3.8-flash-df" in (v.get("models") or {}).get("available", []))
chk("view.limits.max_cost_rub", (v.get("limits") or {}).get("max_cost_rub") == 150)
chk("view.jira.token_not_leaked", "JIRA-SECRET" not in json.dumps(v, ensure_ascii=False))
chk("view.jira.token_set", ((v.get("integrations") or {}).get("jira") or {}).get("token_set") is True)
chk("view.jira.url", ((v.get("integrations") or {}).get("jira") or {}).get("url") == "https://jira.example")

# --- 2) settings_apply (черновик) ---
a2 = make()
r = agent_tab._js_settings_apply(a2, {"model": {"slot": "chat_model", "model": "glm-5.3-flash-df"}})
chk("apply.ok", r.get("ok"), r.get("error"))
chk("apply.dirty", "chat_model" in (r.get("dirty") or []), r.get("dirty"))
chk("apply.no_file_write", json.load(open(CFG, encoding="utf-8")).get("chat_model") == "qwen3.8-flash-df")
r = agent_tab._js_settings_apply(a2, {"model": {"slot": "chat_model", "model": "no-such-model-xyz"}})
chk("apply.badmodel.rejected", r.get("ok") is False, r.get("error"))

# --- 3) settings_save ---
r = agent_tab._js_settings_apply(a2, {"limits": {"max_steps": 77}})
chk("apply2.ok", r.get("ok"), r.get("error"))
r = agent_tab._js_settings_save(a2)
chk("save.ok", r.get("ok"), r.get("error"))
chk("save.saved", r.get("saved") is True, r.get("reason"))
saved = json.load(open(CFG, encoding="utf-8"))
chk("save.file_max_steps", (saved.get("agent") or {}).get("max_steps") == 77)
chk("save.custom_key_kept", (saved.get("_meta") or {}).get("custom_vendor_key") == "сохранить-меня")
chk("save.bak_created", any(f.startswith("config.json.bak_") for f in os.listdir(TMP)))
r = agent_tab._js_settings_save(a2)
chk("save.noop", r.get("saved") is False, r.get("reason"))

# --- 4) settings_repair: РЕАЛИСТИЧНЫЙ битый конфиг (хвостовая запятая + inline-комментарий) ---
good = json.load(open(CFG, encoding="utf-8"))
raw = json.dumps(good, ensure_ascii=False, indent=2)
raw = raw.replace('"api_url": "https://api.example/v1"',
                  '"api_url": "https://api.example/v1",  // inline note от человека')
raw = raw[:-1] + ",\n}"   # хвостовая запятая перед }
with open(CFG, "w", encoding="utf-8") as f:
    f.write(raw)
try:
    json.loads(raw); json_broken = False
except Exception:
    json_broken = True
chk("repair.premise_broken_json", json_broken)
a3 = make()
r = agent_tab._js_settings_repair(a3)
chk("repair.ok", r.get("ok"), r.get("error"))
try:
    fixed = json.loads(open(CFG, encoding="utf-8").read())
    chk("repair.valid_json", True)
    chk("repair.api_url_kept", fixed.get("api_url") == "https://api.example/v1", fixed.get("api_url"))
    chk("repair.custom_key_kept2", (fixed.get("_meta") or {}).get("custom_vendor_key") == "сохранить-меня")
except Exception as e:
    chk("repair.valid_json", False, e)
a4 = make()
r = agent_tab._js_settings_view(a4)
chk("view.after_repair_ok", r.get("ok") is True and not (r.get("view") or {}).get("config_broken"),
    r.get("error") or (r.get("view") or {}).get("config_broken"))

# --- 5) tools: pending/approve/reject/revoke ---
TOOL = os.path.join(TMP, "my_test_tool.py")
plugin_src = '''# -*- coding: utf-8 -*-
"""my_test_tool — тестовый плагин (автотест UI-моста)."""
from __future__ import annotations
import json

__version__ = "0.1"


def my_test_tool(ctx, args):
    return json.dumps({"ok": True, "action": "test"})


PLUGIN = {
    "name": "mytesttool",
    "version": __version__,
    "description": "test",
    "requires": [],
    "tools": [
        {"schema": {"type": "function", "function": {"name": "my_test_tool",
             "description": "test",
             "parameters": {"type": "object", "properties": {}, "required": []}}},
         "handler": my_test_tool, "destructive": False},
    ],
}


def selfcheck(ctx):
    return {"ok": True, "version": __version__}
'''
with open(TOOL, "w", encoding="utf-8") as f:
    f.write(plugin_src)
real_sha = hashlib.sha256(open(TOOL, "rb").read()).hexdigest()

# РЕАЛИСТИЧНОЕ состояние = результат tool_propose: draft в workspace/tools_draft/
DRAFT_DIR = os.path.join(TMP, "workspace", "tools_draft")
os.makedirs(DRAFT_DIR)
DRAFT = os.path.join(DRAFT_DIR, "my_test_tool.py")
shutil.copy2(TOOL, DRAFT)

sys.path.insert(0, os.path.join(ST, "v05_dev"))
import tools_pipeline as tp
con = sqlite3.connect(DB)
con.row_factory = sqlite3.Row
tp.ensure_schema(con)
# имитируем propose: file=draft, sha=реальный, status=pending, selftest=ok
st_json = json.dumps({"ok": True, "name": "my_test_tool"}, ensure_ascii=False)
con.execute("INSERT OR REPLACE INTO tools_pending "
            "(name, file, sha256, purpose, selftest, status, created_at) "
            "VALUES ('my_test_tool', ?, ?, 'тест', ?, 'pending', datetime('now'))",
            (DRAFT, "a" * 64, st_json))   # НЕВЕРНЫЙ sha -> approve должен отказать
con.commit()

a5 = make()
r = agent_tab._js_tools_pending(a5)
chk("pending.ok", r.get("ok"), r.get("error"))
chk("pending.has_item", any((i or {}).get("name") == "my_test_tool" for i in (r.get("items") or [])))

r = agent_tab._js_tools_approve(a5, "my_test_tool")
chk("approve.sha_mismatch_refused", r.get("ok") is False, (r.get("error") or "")[:80])
row = con.execute("SELECT status FROM tools_pending WHERE name='my_test_tool'").fetchone()
chk("approve.mismatch_marked_rejected", row["status"] == "rejected", row["status"])

con.execute("UPDATE tools_pending SET sha256=?, status='pending' WHERE name='my_test_tool'", (real_sha,))
con.commit()
r = agent_tab._js_tools_approve(a5, "my_test_tool")
chk("approve.ok", r.get("ok"), r.get("error"))
row = con.execute("SELECT status, file FROM tools_pending WHERE name='my_test_tool'").fetchone()
chk("approve.db_status", row["status"] == "approved", row["status"])
chk("approve.copied_to_plugins",
    row["file"].startswith(TMP) and "plugins" in row["file"] and os.path.isfile(row["file"]), row["file"])
chk("draft_kept_after_approve", os.path.isfile(DRAFT), DRAFT)

r = agent_tab._js_tools_revoke(a5, "my_test_tool")
chk("revoke.ok", r.get("ok"), r.get("error"))
row = con.execute("SELECT status FROM tools_pending WHERE name='my_test_tool'").fetchone()
chk("revoke.db_status", row["status"] == "revoked", row["status"])

con.execute("UPDATE tools_pending SET status='pending', sha256=? WHERE name='my_test_tool'", (real_sha,))
con.commit()
r = agent_tab._js_tools_reject(a5, "my_test_tool", "лишнее")
chk("reject.ok", r.get("ok"), r.get("error"))
row = con.execute("SELECT status FROM tools_pending WHERE name='my_test_tool'").fetchone()
chk("reject.db_status", row["status"] == "rejected", row["status"])
con.close()

# --- 6) v05_dev отсутствует -> graceful (сбрасываем sys.modules + кэш) ---
real_dir = os.path.join(ST, "v05_dev")
renamed = False
try:
    os.rename(real_dir, real_dir + "_hidden")
    renamed = True
    for k in list(sys.modules):
        if k in ("kg_settings", "tools_pipeline") or k.startswith(("kg_", "tools_pipeline")):
            del sys.modules[k]
    a6 = make()
    r = agent_tab._js_settings_view(a6)
    chk("no_v05.view_graceful", r.get("ok") is False and "v05_dev" in str(r.get("error", "")),
        r.get("error"))
    r = agent_tab._js_tools_pending(a6)
    chk("no_v05.tools_graceful", r.get("ok") is False, r.get("error"))
finally:
    if renamed:
        os.rename(real_dir + "_hidden", real_dir)
    for k in list(sys.modules):
        if k in ("kg_settings", "tools_pipeline"):
            del sys.modules[k]

agent_tab._v05_tools_ctx = _orig_ctx
shutil.rmtree(TMP, ignore_errors=True)
print("==== RESULT: PASS=%d FAIL=%d ====" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)

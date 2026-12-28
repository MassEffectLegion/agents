import os, re, json

BASE = r"E:\df_agents\key_gemma\release\hive_v0.4.4"
out = []
p = out.append

sp = os.path.join(BASE, "hive_agent", "schema.sql")
sql = open(sp, encoding="utf-8").read()
tables = re.findall(r"CREATE\s+(?:VIRTUAL\s+)?TABLE(?:\s+IF NOT EXISTS)?\s+([A-Za-z_0-9\.]+)", sql, re.I)
p("### schema.sql bytes=%d tables=%d" % (len(sql), len(set(tables))))
p("  " + ", ".join(sorted(set(tables))))

st = open(os.path.join(BASE, "hive_agent", "store.py"), encoding="utf-8").read()
p("\n### store.py defs")
p("\n".join("  " + m.group(0).strip()[:100] for m in re.finditer(r"^(?:def|class)\s+\w+[^\n:]*", st, re.M)))

ti = open(os.path.join(BASE, "hive_agent", "tools", "__init__.py"), encoding="utf-8").read()
p("\n### tools/__init__.py defs")
p("\n".join("  " + m.group(0).strip() for m in re.finditer(r"^(?:def|class)\s+\w+", ti, re.M)))

raw = open(os.path.join(BASE, "hive_agent", "tools.json"), encoding="utf-8").read()
try:
    tj = json.loads(raw)
    ks = list(tj.keys()) if isinstance(tj, dict) else [str(type(tj))]
    p("\n### tools.json OK type=%s n=%d" % (type(tj).__name__, len(ks)))
    p("  sample: " + ", ".join([k if isinstance(k, str) else str(k) for k in ks[:40]]))
except Exception as e:
    p("\n### tools.json parse ERR %s len=%d head=%s" % (repr(e)[:80], len(raw), raw[:200]))

cf = open(os.path.join(BASE, "hive_agent", "config.py"), encoding="utf-8").read()
p("\n### config.py defs")
p("\n".join("  " + m.group(0).strip()[:100] for m in re.finditer(r"^(?:def|class)\s+\w+[^\n:]*", cf, re.M)))

# config.example.json tree (may contain comments -> tolerant)
ex_path = os.path.join(BASE, "config.example.json")
txt = open(ex_path, encoding="utf-8-sig").read()
p("\n### config.example.json len=%d top keys (regex)" % len(txt))
p("  " + ", ".join(sorted(set(re.findall(r'^\s{2}"([a-z_0-9]+)"\s*:', txt, re.M)))))
p("  nested(l4): " + ", ".join(sorted(set(re.findall(r'^\s{4}"([a-z_0-9]+)"\s*:', txt, re.M)))))
bad = None
try:
    json.loads(txt)
except Exception as e:
    bad = repr(e)[:120]
p("  json.loads -> %s" % ("OK" if bad is None else "FAIL " + bad))

al = open(os.path.join(BASE, "hive_agent", "agent_loop.py"), encoding="utf-8").read()
p("\n### agent_loop.py defs (%d lines)" % al.count("\n"))
p("\n".join("  " + m.group(0).strip() for m in re.finditer(r"^(?:def|class|    def)\s+\w+", al, re.M)))

at = open(os.path.join(BASE, "agent_tab.py"), encoding="utf-8").read()
p("\n### agent_tab.py defs (%d lines)" % at.count("\n"))
p("\n".join("  " + m.group(0).strip() for m in re.finditer(r"^(?:def|class|    def)\s+\w+", at, re.M)))

ap = open(os.path.join(BASE, "agent_api.py"), encoding="utf-8").read()
p("\n### agent_api.py (%d lines)" % ap.count("\n"))
p("\n".join("  " + m.group(0).strip()[:100] for m in re.finditer(r"^(?:def|class|    def)\s+\w+", ap, re.M)))

cli = open(os.path.join(BASE, "hive_client.py"), encoding="utf-8").read()
p("\n### hive_client.py (%d lines) defs" % cli.count("\n"))
p("\n".join("  " + m.group(0).strip()[:100] for m in re.finditer(r"^(?:def|class|    def)\s+\w+", cli, re.M)))

man = open(os.path.join(BASE, "MANIFEST.json"), encoding="utf-8").read()
p("\n### MANIFEST.json (%d bytes)" % len(man))
p(man[:1500])

txt_out = "\n".join(out)
open(r"E:\df_agents\key_gemma\workspace\tools\199251a8\kg_code_digest.txt", "w", encoding="utf-8").write(txt_out)
print(txt_out[:7500])
print("\n[TOTAL]", len(txt_out))

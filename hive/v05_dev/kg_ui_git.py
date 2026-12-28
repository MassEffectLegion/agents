import os, re

BASE = r"E:\df_agents\key_gemma\release\hive_v0.4.4"
out = []
p = out.append

h = open(os.path.join(BASE, "ui", "index.html"), encoding="utf-8").read()
p("### index.html len=%d" % len(h))
p("data-tab: " + ", ".join(sorted(set(re.findall(r'data-tab="([^"]+)"', h)))))
p("ids: " + ", ".join(sorted(set(re.findall(r'id="([^"]{2,40})"', h)))[:70]))
words = ["settings","Настройк","интеграц","Интеграц","Инструмент","модели","Модели","Токен","token","пароль","SQLite","sqlite","ланировщик","чередь","queue","Агент","агент"]
p("words present: " + ", ".join(w for w in words if w in h))

aj = open(os.path.join(BASE, "ui", "agent.js"), encoding="utf-8").read()
p("\n### agent.js len=%d" % len(aj))
funcs = set()
for m in re.finditer(r"function\s+(\w+)", aj):
    funcs.add(m.group(1))
for m in re.finditer(r"(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?function", aj):
    funcs.add(m.group(1))
for m in re.finditer(r"(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>", aj):
    funcs.add(m.group(1))
p("funcs(%d): %s" % (len(funcs), ", ".join(sorted(funcs))))
p("pywebview api calls: " + ", ".join(sorted(set(re.findall(r"api\.(\w+)\(", aj)))))

for d in ["git_hive_v040", "git_hive_v042", "git_hive_v043"]:
    dd = os.path.join(r"E:\df_agents\key_gemma\release", d)
    p("\n### %s exists=%s" % (d, os.path.isdir(dd)))
    if not os.path.isdir(dd):
        continue
    p("  entries: " + ", ".join(sorted(os.listdir(dd))[:25]))
    cfg = os.path.join(dd, ".git", "config")
    if os.path.isfile(cfg):
        p("  GIT CONFIG: " + open(cfg, encoding="utf-8", errors="replace").read().replace("\n", " | ")[:400])

p("\n### hive_client.spec")
p(open(os.path.join(BASE, "hive_client.spec"), encoding="utf-8").read())

b = open(os.path.join(BASE, "build.bat"), encoding="utf-8", errors="replace").read()
p("\n### build.bat key lines")
p("\n".join("  " + l.strip() for l in b.splitlines() if any(k in l.lower() for k in ("pyinstaller", "exclude", "xcopy", "copy ", "spec"))))

p("\n### README.txt (1200)")
p(open(os.path.join(BASE, "README.txt"), encoding="utf-8", errors="replace").read()[:1200])

txt = "\n".join(out)
open(r"E:\df_agents\key_gemma\workspace\tools\199251a8\kg_ui_git.txt", "w", encoding="utf-8").write(txt)
print(txt[:7500])
print("\n[TOTAL]", len(txt))

import os, glob, json, datetime
paths = ["H:\\agents\\workdir", "H:\\agents\\workdir\\plan", "H:\\agents\\workdir\\sharedirs",
         "E:\\df_agents\\key_gemma\\workspace\\tools", "E:\\df_agents\\shared"]
for p in paths:
    try:
        ex = os.path.isdir(p)
        n = len(os.listdir(p)) if ex else -1
        print(p, "EXISTS" if ex else "MISSING", "entries=", n)
    except Exception as e:
        print(p, "ERR", repr(e)[:120])

print("--- files 199251a8 anywhere (plan/sharedirs/workspace), last 3h ---")
cutoff = datetime.datetime.now().timestamp() - 3*3600
roots = ["H:\\agents\\workdir", "E:\\df_agents"]
hits = 0
for r in roots:
    if not os.path.isdir(r):
        continue
    for dirpath, dirnames, filenames in os.walk(r):
        dirnames[:] = [d for d in dirnames if d not in ("release", "dist", "build", ".git", "__pycache__", "logs")]
        for f in filenames:
            if "199251a8" in f:
                fp = os.path.join(dirpath, f)
                try:
                    st = os.stat(fp)
                except Exception:
                    continue
                print("HIT", fp, st.st_size, datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec='seconds'))
                hits += 1
print("total hits:", hits)

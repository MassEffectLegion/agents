import os, socket, subprocess, shutil, sys, datetime

WS = r"E:\df_agents\key_gemma\workspace\tools\199251a8"
SRC = r"E:\df_agents\key_gemma\release\hive_v0.4.4"
DST = os.path.join(WS, "git_stage", "hive")
GIT = r"E:\Git\cmd\git.exe"

def sh(args, cwd=None, timeout=180):
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, shell=False)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 900, "", repr(e)[:200]

rc, out, err = sh([GIT, "--version"])
print("git:", rc, out or err)
if rc != 0:
    sys.exit(0)

EXCLUDE_EXT = {".exe", ".dll", ".pyd", ".zip", ".7z", ".pyc"}
MAXSZ = 3 * 1024 * 1024
os.makedirs(DST, exist_ok=True)

copied = skipped = 0
for dirpath, dirnames, filenames in os.walk(SRC):
    rel = os.path.relpath(dirpath, SRC)
    top = rel.split(os.sep)[0]
    if top in ("dist", "build", "__pycache__"):
        dirnames[:] = []
        continue
    for f in filenames:
        ext = os.path.splitext(f)[1].lower()
        src = os.path.join(dirpath, f)
        try:
            sz = os.path.getsize(src)
        except Exception:
            continue
        if ext in EXCLUDE_EXT or sz > MAXSZ:
            skipped += 1
            continue
        dst = os.path.join(DST, rel, f)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.copy2(src, dst); copied += 1
        except Exception as e:
            print("COPY FAIL", f, repr(e)[:80])
print("copied=", copied, "skipped=", skipped)

open(os.path.join(DST, ".gitignore"), "w", encoding="utf-8").write(
    "*.exe\n*.dll\n*.pyd\n*.zip\n__pycache__/\ndist/\nbuild/\n*.pyc\n*.db\n*.db-wal\n*.db-shm\nconfig.json\n*.log\n")
open(os.path.join(DST, "STAGING_NOTE.md"), "w", encoding="utf-8").write(
    "# hive v0.4.4 (staging исходников)\n\n"
    "Источник: E:/df_agents/key_gemma/release/hive_v0.4.4 (принятый релиз).\n"
    "В staging НЕ включены: *.exe (2 x 44 MB), *.zip, сборочные каталоги, config.json (секреты), sqlite-базы.\n"
    "Задача: 199251a8 (v0.5.0). Staging: " + datetime.datetime.now().astimezone().isoformat(timespec="seconds") + "\n"
    "Push в http://192.0.2.88/root/hive/ - ТОЛЬКО после `git ls-remote` (не затереть чужую историю 0.2.0) и GO человека.\n")

if not os.path.isdir(os.path.join(DST, ".git")):
    print("init:", sh([GIT, "init", "-b", "main", DST])[1][:200])
print("add rc:", sh(["git", "add", "-A"], DST, 200)[0] if shutil.which("git") else sh([GIT, "add", "-A"], DST, 200)[0])
env_add = sh([GIT, "add", "-A"], DST, 240)
print("add:", env_add[0], (env_add[2] or "")[:200])
rc, out, err = sh([GIT, "-c", "user.name=key_gemma", "-c", "user.email=key_gemma@datafort.local",
                   "commit", "-q", "-m", "v0.4.4: исходники принятого релиза (staging для 199251a8 / v0.5.0)"], DST, 240)
print("commit rc=", rc, (out or err)[:300])
print("log:", sh([GIT, "log", "--oneline", "-3"], DST)[1])
tracked = sh([GIT, "ls-files"], DST)[1].splitlines()
print("tracked files:", len(tracked))
print("sample:", ", ".join(tracked[:12]))

# probe gitea на :80 (дешёвый HTTP-запрос)
try:
    import urllib.request
    for url in ["http://192.0.2.88/", "http://192.0.2.88/root/hive", "http://192.0.2.88/explore"]:
        try:
            r = urllib.request.urlopen(url, timeout=6)
            body = r.read(400).decode("utf-8", "replace")
            print("HTTP", url, r.status, r.headers.get("Server"), "|", body[:160].replace("\n", " "))
        except Exception as e:
            print("HTTP", url, "ERR", repr(e)[:120])
except Exception as e:
    print("urllib err", e)

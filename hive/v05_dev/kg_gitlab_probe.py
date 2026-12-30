import subprocess, os

GIT = r"E:\Git\cmd\git.exe"
env = dict(os.environ)
env["GIT_TERMINAL_PROMPT"] = "0"   # запретить интерактивный запрос логина (иначе висит)
env["GCM_INTERACTIVE"] = "never"

for url in ["http://192.0.2.88/root/hive.git",
            "http://192.0.2.88/root/hive.git/info/refs?service=git-upload-pack"]:
    try:
        r = subprocess.run([GIT, "ls-remote", "--heads", url], capture_output=True, text=True,
                           timeout=45, env=env, shell=False)
        print("URL", url)
        print("  rc=", r.returncode)
        print("  out=", (r.stdout or "")[:400].replace("\n", " | "))
        print("  err=", (r.stderr or "")[:400].replace("\n", " | "))
    except Exception as e:
        print("URL", url, "EXC", repr(e)[:150])

# что реально отдаёт проект: ищем признаки "Project Not Found" vs "Sign in"
import urllib.request, urllib.error
for url in ["http://192.0.2.88/root/hive",
            "http://192.0.2.88/root/hive.git/info/refs?service=git-upload-pack",
            "http://192.0.2.88/api/v4/projects/root%2Fhive",
            "http://192.0.2.88/help"]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "kg-probe"})
        r = urllib.request.urlopen(req, timeout=8)
        body = r.read(700).decode("utf-8", "replace")
        tag = []
        for k in ["Sign in", "sign_in", "Not Found", "404", "hive", "Projects", "username", "password", "GitLab"]:
            if k.lower() in body.lower():
                tag.append(k)
        print("HTTP", url, r.status, "final=", r.geturl(), "tags=", tag)
    except urllib.error.HTTPError as e:
        print("HTTP", url, "code", e.code, e.reason)
    except Exception as e:
        print("HTTP", url, "ERR", repr(e)[:120])

import os, shutil, socket, datetime, subprocess, glob

print("now local:", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))

cands = []
for base in [r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files\Git\bin\git.exe",
             r"C:\Program Files (x86)\Git\cmd\git.exe", r"D:\Git\cmd\git.exe",
             r"E:\Git\cmd\git.exe", r"C:\Users\Public\git\cmd\git.exe",
             r"C:\Program Files\Microsoft Visual Studio\2022\Community\Common7\IDE\common\Microsoft.TeamFoundation.Git.git.exe"]:
    cands.append(base)
print("which(git):", shutil.which("git"))
for c in cands:
    if os.path.isfile(c):
        print("FOUND", c)
# broad search in likely roots (bounded)
for root in [r"C:\Program Files", r"C:\Program Files (x86)", r"E:\\", r"D:\\"]:
    if not os.path.isdir(root):
        continue
    try:
        entries = os.listdir(root)
    except Exception:
        continue
    for e in entries:
        if "git" in e.lower():
            print("dir-like:", os.path.join(root, e))

# gitea ports
def chk(host, port, t=2.0):
    try:
        s = socket.create_connection((host, port), timeout=t); s.close(); return "OPEN"
    except Exception as e:
        return "CLOSED"

for port in [80, 3000, 3001, 22, 9000]:
    print("192.0.2.88:%d ->" % port, chk("192.0.2.88", port))
print("VPN recheck 198.51.100.32:22 ->", chk("198.51.100.32", 22, 4.0))
print("dfcloud 443 ->", chk("aihive.dfcloud.ru", 443, 4.0))

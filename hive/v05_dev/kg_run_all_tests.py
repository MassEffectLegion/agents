import subprocess, sys, os, time, json
WS = r"E:\df_agents\key_gemma\workspace\tools\199251a8"
SUITES = ["test_migration_v1_to_v2.py", "test_queue_v2.py", "test_plugin_agentops.py",
          "test_settings_v2.py", "test_paths_v2.py"]
env = dict(os.environ); env["PYTHONDONTWRITEBYTECODE"] = "1"; env["PYTHONIOENCODING"] = "utf-8"
total_p = total_f = 0
lines = []
for s in SUITES:
    p = os.path.join(WS, s)
    t0 = time.time()
    try:
        r = subprocess.run([sys.executable, p], cwd=WS, capture_output=True, text=True,
                           timeout=300, env=env)
        out = (r.stdout or "") + (r.stderr or "")
        m = [l for l in out.splitlines() if l.startswith("RESULT:")]
        summary = m[-1] if m else ("rc=%d NO_RESULT_TAIL: %s" % (r.returncode, out.strip()[-200:]))
        # парсим PASS/FAIL
        import re
        mp = re.search(r"PASS=(\d+)\s+FAIL=(\d+)", summary)
        if mp:
            total_p += int(mp.group(1)); total_f += int(mp.group(2))
        else:
            total_f += 1
        lines.append("%-32s rc=%d  %s  (%.1fs)" % (s, r.returncode, summary, time.time() - t0))
    except Exception as e:
        total_f += 1
        lines.append("%-32s EXC %s" % (s, repr(e)[:120]))
print("\n".join(lines))
print("\n=== ИТОГ: PASS=%d FAIL=%d ===" % (total_p, total_f))
print("python:", sys.version.split()[0], "| time:", time.strftime("%H:%M:%S"))
json.dump({"pass": total_p, "fail": total_f, "suites": lines},
          open(os.path.join(WS, "test_summary.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

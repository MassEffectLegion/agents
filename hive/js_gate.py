"""js_gate.py — 0.9.15 (ревью qwen4-max): JS-гейт сборки.
   Проверяет, что ВСЕ ui/*.js парсятся (нет SyntaxError — класс бага «мёртвые
   кнопки» 0.9.14: agent.js с ошибкой парсинга убивал ВСЕ click-хендлеры).
   Если parser недоступен (нет ни esprima, ни node) — WARN, не fail."""
import os, sys

def find_parser():
    try:
        import esprima  # noqa
        return "esprima"
    except Exception:
        pass
    import shutil
    if shutil.which("node") or shutil.which("nodejs"):
        return "node"
    return None

def check_js(path, parser):
    src = open(path, encoding="utf-8").read()
    if parser == "esprima":
        import esprima
        try:
            esprima.parseScript(src)
            return True, ""
        except Exception as e:
            return False, str(e)
    if parser == "node":
        import shutil, subprocess
        exe = shutil.which("node") or shutil.which("nodejs")
        r = subprocess.run([exe, "--check", path], capture_output=True, text=True)
        return (r.returncode == 0), (r.stderr or r.stdout).strip()
    return True, ""

def main():
    ui = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
    parser = find_parser()
    files = [f for f in sorted(os.listdir(ui)) if f.endswith(".js")]
    if not parser:
        print("JS-GATE WARN: no parser (esprima/node) — skipped. pip install esprima.")
        return 0
    print("JS-GATE: %s over %d files" % (parser, len(files)))
    bad = 0
    for f in files:
        ok, err = check_js(os.path.join(ui, f), parser)
        print("  %s %s%s" % ("OK  " if ok else "FAIL", f, (": " + err[:160]) if not ok else ""))
        if not ok:
            bad += 1
    if bad:
        print("JS-GATE FAIL: %d file(s)" % bad)
        return 1
    print("JS-GATE PASS: all %d ui/*.js parse OK" % len(files))
    return 0

if __name__ == "__main__":
    sys.exit(main())

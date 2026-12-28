# -*- coding: utf-8 -*-
"""test_release_v052.py — приёмка сборки hive 0.7.0 (v05_dev, задача 1f2e9eab).

GO человека 21.12 (HR 49549472): «го тебе на сборку exe 0.7.0». Тест проверяет
НЕ «модуль импортируется», а то, что правки доехали до СОБРАННОГО exe — урок
«тихого ужаса» 0.5.0 (код в репозитории есть, в бандле — нет) и урока догфуда
0.3.6 (_safe_url). Две фазы:

  фаза pre  (без exe): синтаксис правленых файлов; оба spec содержат GUI-стек
       (webview+winforms — port P0 alfa 4736a782) и datas v05_dev; APP_VERSION;
       сборочное окружение (.buildenv: pyinstaller+webview) — читаем каталог;
  фаза post (--exe DIR): TOC-скан хвоста exe (RAG af66e350): GUI-стек + v05_dev
       + s4_budget + kg_prompts + prompts\\mid.agent.yaml (иначе source=builtin =
       ТИХАЯ деградация YAML-промтов s5); --version exe = 0.7.0;
       --mode agent-selftest внутри exe (ожидаем 14 PASS/0 FAIL, SKIP допустим).

Запуск: python v05_dev/test_release_v052.py [path\\to\\repo] [--exe dist]
Ожидание: PASS=N FAIL=0. Без --exe фаза post = SKIP (не FAIL): полный прогон
приёмки делает сборщик после PyInstaller.
"""
import io
import os
import re
import subprocess
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--")
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXE_DIR = None
for i, a in enumerate(sys.argv):
    if a == "--exe" and i + 1 < len(sys.argv):
        EXE_DIR = os.path.abspath(sys.argv[i + 1])

PASS, FAIL, SKIP = [], [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" | " + str(extra)[:150]) if extra else ""))


def skip(label, why):
    SKIP.append(label)
    print("  SKIP %s | %s" % (label, why))


BUILDENV = r"E:\df_agents\key_gemma\workspace\tools\199251a8\git_stage\beechat\.buildenv"  # venv физически в beechat-каталоге (переименование репо его не переносило)

# ---------------- фаза pre: исходники ----------------
print("== фаза pre: исходники/окружение ==")
files = ["hive_client.py", "hive_client.spec", "hive_client_console.spec"]
codes = []
for f in files:
    p = os.path.join(REPO, f)
    try:
        with io.open(p, encoding="utf-8") as fh:
            src = fh.read()
        if f.endswith(".py"):
            compile(src, p, "exec")
        codes.append((f, src))
    except Exception as e:  # noqa: BLE001
        codes.append((f, ""))
        chk("syntax:%s" % f, False, "%s: %s" % (type(e).__name__, e))
chk("syntax 3 files compiled", len([1 for f, s in codes if s]) == 3)

d = dict(codes)
for f in ("hive_client.spec", "hive_client_console.spec"):
    s = d.get(f, "")
    chk("spec:%s gui_hiddenimports" % f,
        "'webview'" in s and "webview.platforms.winforms" in s,
        "port P0 alfa 4736a782 — без этого exe молча в tkinter")
    # 0.9.0 (70278415): каталога v05_dev/kg_prompts не существует с 0.8.2+
    # (kg_prompts.py едет внутри datas v05_dev; TOC-проба бандла — в фазе post).
    chk("spec:%s datas ui+hive_agent+v05_dev" % f,
        "('ui', 'ui')" in s and "('hive_agent', 'hive_agent')" in s
        and "('v05_dev', 'v05_dev')" in s)
    chk("spec:%s console-flag correct" % f,
        ("console=True" if "console" in f else "console=False") in s)

cl = d.get("hive_client.py", "")
#0.8.0(f32c37c9): версия self-consistent — ожидаемая берётся из исходника
import re as _re
_m = _re.search(r'APP_VERSION\s*=\s*"([^"]+)"', cl)
APPV = _m.group(1) if _m else ""
chk("APP_VERSION == %s (из исходника)" % (APPV or "?"),
    bool(APPV) and ('APP_VERSION = "%s"' % APPV) in cl)
chk("tkinter-fallback warning (port alfa P1)",
    "неполная сборка (без GUI-стека)" in cl)
# 0.8.1 (f32c37c9 R1-R7, HR 1fe4d90e): S7 удалён -> проверяем НОВЫЙ контракт UI
html = io.open(os.path.join(REPO, "ui", "index.html"), encoding="utf-8").read()
ajs = io.open(os.path.join(REPO, "ui", "agent.js"), encoding="utf-8").read()
chk("0.9.1 tabs == 5 (chat/settings/tasks/backlog/archive)",
    html.count('data-tab=') == 5 and 'data-tab="agent"' not in html)
# 0.9.2 (SOW HR 7dbba4eb): блок «Логика работы агентов» удалён — accordion 7 -> 6.
chk("0.9.2 accordions == 6 (Логика удалена) + sticky bar",
    html.count('<details class="settings-acc">') == 6 and
    "settings-actions-bar sticky-top" in html)
chk("0.9.2 legacy logic block gone",
    "Логика работы агентов</summary>" not in html)
chk("0.9.2 whisper panel live (file+model+btn+result)",
    'id="tr-file"' in html and 'id="tr-model"' in html and
    'id="btn-transcribe"' in html and 'id="tr-result"' in html)
ajs_app = io.open(os.path.join(REPO, "ui", "app.js"), encoding="utf-8").read()
chk("0.9.2 app.js btn-transcribe wired to transcribe_audio",
    'btn-transcribe' in ajs_app and "transcribe_audio(" in ajs_app)
_ajs_code = re.sub(r"/\*.*?\*/", "", ajs, flags=re.S)   # маркеры 0.8.1 — в комментариях
chk("0.8.1 S7 removed (html+js)",
    ('id="set-mode"' not in html) and ("renderModeSlots" not in _ajs_code))
chk("0.8.1 no chat-model select + no role",
    ('id="set-chat-model"' not in html) and ('id="agent-role"' not in html) and
    ('slot: "chat_model"' not in ajs))
chk("0.8.1 orchestration + level_opts alive",
    ("function renderOrchestration" in ajs) and ("function collectModeOpts" in ajs))
# YAML-промты на месте (s5) — без них в exe будет ТИХАЯ деградация builtin
pdir = os.path.join(REPO, "v05_dev", "prompts")
need_yaml = ["basic.agent.yaml", "mid.agent.yaml", "mid.reviewer.yaml",
             "high.agent.yaml", "high.coordinator.yaml", "high.reviewer.yaml",
             "user_task_template.yaml"]
missing = [y for y in need_yaml if not os.path.isfile(os.path.join(pdir, y))]
chk("prompts/*.yaml present (7)", not missing, missing or "7/7")

pyi = os.path.join(BUILDENV, "Lib", "site-packages", "pyinstaller-6.22.3.dist-info")
wv = os.path.join(BUILDENV, "Lib", "site-packages", "webview")
chk("build env .buildenv (pyinstaller+webview)", os.path.isdir(pyi) and os.path.isdir(wv),
    "venv py3.14 + pyinstaller 6.22.3 + pywebview 6.2.1")

# ---------------- фаза post: собранный exe ----------------
print("== фаза post: собранный exe ==")
if not EXE_DIR:
    skip("exe TOC/version/selftest", "нет --exe DIR (запускается после сборки)")
else:
    TAIL = 18 * 1024 * 1024

    def toc_probes(exe):
        with open(exe, "rb") as f:
            data = f.read()
        tail = data[-TAIL:]
        probes = {
            "webview": [b"webview"],
            "pythonnet": [b"pythonnet"],
            "WebView2": [b"Microsoft.Web.WebView2"],
            "v05_dev/kg_settings": [b"v05_dev/kg_settings.py", b"v05_dev\\kg_settings.py"],
            "s4_budget": [b"s4_budget"],
            "kg_prompts": [b"kg_prompts"],
            "prompts/mid.agent.yaml": [b"prompts/mid.agent.yaml", b"prompts\\mid.agent.yaml"],
            "prompts/user_task_template": [b"user_task_template"],
        }
        return {k: any(re.findall(re.escape(p), tail) for p in ps) for k, ps in probes.items()}, len(data)

    console_exe = os.path.join(EXE_DIR, "hive_client_console.exe")
    gui_exe = os.path.join(EXE_DIR, "hive_client.exe")
    for exe in (console_exe, gui_exe):
        name = os.path.basename(exe)
        if not os.path.isfile(exe):
            chk("exe exists: %s" % name, False, exe)
            continue
        chk("exe exists: %s" % name, True)
        res, size = toc_probes(exe)
        bad = [k for k, v in res.items() if not v]
        chk("TOC %s: состав полный" % name, not bad and size > 15 * 1024 * 1024,
            "miss=%s size=%.1fMB" % (bad or "none", size / 1048576.0))
        # --version
        try:
            r = subprocess.run([exe, "--version"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=120)
            chk("version %s == %s" % (name, APPV), APPV in (r.stdout or ""),
                (r.stdout or r.stderr).strip()[:80])
        except Exception as e:  # noqa: BLE001
            chk("version %s" % name, False, "%s" % type(e).__name__)
    # agent-selftest внутри exe (сильнейшая проверка ядра в бандле; cwd=dist —
    # иначе app_dir путается, RAG 199251a8_c288)
    if os.path.isfile(console_exe):
        try:
            r = subprocess.run([console_exe, "--mode", "agent-selftest"],
                               cwd=EXE_DIR, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=600)
            out = (r.stdout or "") + (r.stderr or "")
            # Итог selftest печатается строкой «ИТОГО: 14 PASS, 1 SKIP, 0 FAIL» —
            # считать по НЕЙ; naive count(«FAIL») ловит и саму строку «0 FAIL»
            # (ложный FAIL, поймано на приёмке 0.7.0).
            m = re.search(r"(\d+)\s*PASS,\s*(\d+)\s*SKIP,\s*(\d+)\s*FAIL", out)
            ok_sum = bool(m) and int(m.group(1)) >= 12 and int(m.group(3)) == 0
            chk("frozen agent-selftest >=12 PASS / 0 FAIL",
                ok_sum and r.returncode == 0,
                "rc=%s summary=%s" % (r.returncode,
                                      (m.group(0) if m else out.strip()[-120:])))
        except Exception as e:  # noqa: BLE001
            chk("frozen agent-selftest", False, "%s: %s" % (type(e).__name__, e))

print("PASS=%d FAIL=%d SKIP=%d" % (len(PASS), len(FAIL), len(SKIP)))
if FAIL:
    print("FAILED: " + "; ".join(FAIL))
sys.exit(1 if FAIL else 0)

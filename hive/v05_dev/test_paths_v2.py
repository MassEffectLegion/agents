"""Тест kg_paths.py (199251a8, пункт 3 ТЗ): пути портативного пакета и «зашитый» python.
Запуск: python test_paths_v2.py"""
import io, json, os, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kg_paths as KP

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print(f"  PASS {name}")
    else: fail += 1; print(f"  FAIL {name} {extra}")

print("[1] честный ответ про зашитый python")
py = KP.bundled_python()
check("есть kind/version/executable", py["kind"] in ("frozen-interpreter", "source-interpreter")
      and py["version"].count(".") == 2 and os.path.isabs(py["executable"]), str(py)[:150])
check("note честно объясняет интерпретатор (без выдуманного python.exe внутри exe)",
      "stdlib" in py["note"] and ("python.exe" in py["note"] or "исходников" in py["note"]),
      py["note"][:140])
check("is_frozen() булев", isinstance(KP.is_frozen(), bool))

tmp = tempfile.mkdtemp(prefix="kg_paths_")
print("[2] ensure_layout: идемпотентно, пишет только внутри root")
lay = KP.ensure_layout(tmp)
for k in ("workspace", "tools", "tools_draft", "logs", "plugins", "vendor"):
    check("создан " + k, os.path.isdir(lay[k]) and os.path.isabs(lay[k]), lay.get(k))
check("db/config пути посчитаны", lay["db"].endswith("hive.db") and lay["config"].endswith("config.json"))
check("created непустой при первом вызове", len(lay["created"]) == 6, str(lay["created"]))
lay2 = KP.ensure_layout(tmp)
check("второй вызов ничего не создаёт", lay2["created"] == [], str(lay2["created"]))
check("за предел root ничего не создавалось", sorted(os.listdir(tmp)) == sorted(
    ["logs", "plugins", "workspace"]), str(os.listdir(tmp)))

print("[3] task_dir: санитизация имени (защита от path traversal)")
d = KP.task_dir("199251a8-f781-4400-b07b-8573a25d428a", tmp)
check("обычный id внутри workspace/tools", d.startswith(KP.workspace_dir(tmp)) and "199251a8" in d, d)
evil = KP.task_dir("../../../../Windows", tmp)
check("traversal НЕ выводит за root", evil.startswith(KP.workspace_dir(tmp)), evil)
check("traversal-имя очищено", "Windows" in evil and ".." not in evil, evil)
check("пустой id -> default", KP.task_dir("", tmp).endswith("default"))
check("странные символы вырезаны", "/" not in os.path.basename(KP.task_dir("a/b\\c:d*", tmp)))

print("[4] is_safe_write")
check("внутри root разрешено", KP.is_safe_write(os.path.join(tmp, "workspace", "x.py"), tmp))
check("в корне root разрешено", KP.is_safe_write(os.path.join(tmp, "config.json"), tmp))
check("вне root запрещено", not KP.is_safe_write(os.path.join(os.environ.get("TEMP", "C:\\Windows"), "evil.py"), tmp))
check("другой диск не считается нашим", not KP.is_safe_write("D:\\other\\x.py", tmp))
check("..-путь наружу запрещён", not KP.is_safe_write(os.path.join(tmp, "..", "outside.py"), tmp))

print("[5] find_external_python: без обхода дисков, не возвращает себя")
ext = KP.find_external_python()
check("есть found/candidates/note", isinstance(ext["found"], bool) and isinstance(ext["candidates"], list))
check("текущий интерпретатор исключён", os.path.abspath(sys.executable) not in ext["candidates"],
      str(ext["candidates"][:2]))
check("все кандидаты — реальные файлы python.exe",
      all(os.path.isfile(c) and os.path.basename(c).lower() == "python.exe" for c in ext["candidates"]),
      str(ext["candidates"][:3]))
ext2 = KP.find_external_python(extra_dirs=[tmp])
check("extra_dirs не добавил мусора", len(ext2["candidates"]) == len(ext["candidates"]),
      f"{len(ext)} -> {len(ext2)}")

print("[6] layout_report / __main__")
rep = json.loads(KP.layout_report(tmp))
check("report валидный JSON с app_dir/python", rep["app_dir"] == os.path.abspath(tmp)
      and "python_version" in rep, str(rep)[:150])
check("app_dir() абсолютный и существует", os.path.isabs(KP.app_dir()) and os.path.isdir(KP.app_dir()))
# отчёт — в системный temp: файл рядом с тестом попадает в `git status` проверяемого дерева
io.open(os.path.join(tempfile.gettempdir(), "kg_paths_smoke.txt"), "w", encoding="utf-8").write(KP.layout_report(tmp))

shutil.rmtree(tmp, ignore_errors=True)
print(f"\nRESULT: PASS={ok} FAIL={fail}")
sys.exit(1 if fail else 0)

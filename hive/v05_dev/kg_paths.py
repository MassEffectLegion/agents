"""kg_paths.py — пути и «зашитый» Python портативного hive (задача 199251a8, пункт 3 ТЗ).

ТЗ человека: «все свои одноразовые инструменты агент создаёт в каталоге workspace и применяет их
оттуда, используя python, который будет зашит в exe файле и в dll файлах».

Что здесь на самом деле означает «зашитый python» (важно не обмануть пользователя):
  * PyInstaller --onefile кладёт интерпретатор CPython + его DLL внутрь exe — он И ЕСТЬ зашит,
    это тот python, на котором работает агент. Он доступен НЕ как «python.exe», а как
    текущий процесс: sys.executable (в frozen = hive_client.exe) и sys._MEIPASS (распаковка).
  * Сторонних библиотек внутри НЕТ (site-packages заморожены на момент сборки). Поэтому инструмент
    агента обязан деградировать на stdlib; при нехватке либы — явная ошибка с подсказкой
    (per ARCHITECTURE_v05_646a286d.md §1.3), а не молчаливое падение.
  * Отдельный python.exe на машине пользователя может потребоваться для скриптов с тяжёлыми
    либами — ищем его безопасно (только явно разрешённые пути, без «просканируем весь диск»).

Правила: только stdlib; никакого создания каталогов вне разрешённых (кэш рядом с exe/в workdir);
все пути абсолютные; функции чистые (не падают, если чего-то нет).
"""
from __future__ import annotations

import json
import os
import sys

__version__ = "0.1"

WORKSPACE_DIRNAME = "workspace"
TOOLS_DIRNAME = "tools"
DRAFT_DIRNAME = "tools_draft"
LOGS_DIRNAME = "logs"
DB_FILENAME = "hive.db"
CONFIG_FILENAME = "config.json"
PLUGINS_DIRNAME = "plugins"
VENDOR_DIRNAME = "vendor"
# внешний интерпретатор ищем ТОЛЬКО здесь (без обхода дисков)
PYTHON_SEARCH_DIRS = (
    r"C:\Program Files\Python313", r"C:\Program Files\Python312", r"C:\Program Files\Python311",
    r"C:\Program Files\Python310", r"C:\Program Files\Python39", r"C:\Program Files\Python38",
    r"C:\Python313", r"C:\Python312", r"C:\Python311", r"C:\Python310",
)


def is_frozen() -> bool:
    """Собранный exe (PyInstaller) или запуск из исходников."""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> str:
    """Каталог «рядом с которым» живёт портативный пакет: рядом с exe либо рядом с hive_agent."""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    here = os.path.abspath(__file__)
    # из исходников kg_paths.py может лежать и в v05_dev/, и рядом с hive_agent/
    for up in (0, 1, 2):
        cand = os.path.dirname(os.path.dirname(here)) if up else here
        if os.path.isdir(os.path.join(cand, "hive_agent")) or os.path.isfile(
                os.path.join(cand, "hive_client.py")):
            return cand
    return os.path.dirname(here)


def bundled_python() -> dict:
    """Честный ответ про «зашитый python»: чем реально выполняется агент.

    Возвращает {kind, executable, version, dll_dir, unpacked_dir, note} — чтобы в UI
    не врть про «встроенный python.exe», которого в onefile нет.
    """
    ver = "%d.%d.%d" % sys.version_info[:3]
    if is_frozen():
        unpacked = getattr(sys, "_MEIPASS", "") or ""
        return {
            "kind": "frozen-interpreter",
            "executable": os.path.abspath(sys.executable),
            "version": ver,
            "dll_dir": os.path.dirname(os.path.abspath(sys.executable)),
            "unpacked_dir": unpacked,
            "note": ("Интерпретатор CPython " + ver + " зашит в exe (PyInstaller onefile) и "
                     "выполняется из " + (unpacked or "<не распаковано>") + ". "
                     "Отдельного python.exe внутри exe НЕТ; сторонних библиотек внутри тоже нет — "
                     "инструмент агента должен работать на stdlib."),
        }
    return {
        "kind": "source-interpreter",
        "executable": os.path.abspath(sys.executable),
        "version": ver,
        "dll_dir": os.path.dirname(os.path.abspath(sys.executable)),
        "unpacked_dir": "",
        "note": ("Запуск из исходников: системный Python " + ver + ". Отдельного python.exe "
                 "внутри пакета нет; сторонних библиотек не ждём - инструмент агента должен "
                 "работать на stdlib."),
    }


def find_external_python(extra_dirs: list | None = None) -> dict:
    """Поиск СИСТЕМНОГО python для скриптов, которым нужны тяжёлые библиотеки.

    Только явно перечисленные каталоги + PATH (через shutil.which). Обход дисков запрещён:
    на рабочих машинах это долго и выглядит как разведка.
    """
    cand = []
    for d in list(PYTHON_SEARCH_DIRS) + [str(x) for x in (extra_dirs or []) if x]:
        p = os.path.join(d, "python.exe")
        if os.path.isfile(p):
            cand.append(os.path.abspath(p))
    try:
        import shutil
        w = shutil.which("python") or shutil.which("python3")
        if w and os.path.isfile(w):
            cand.append(os.path.abspath(w))
    except Exception:  # noqa: BLE001
        pass
    me = os.path.abspath(sys.executable)
    cand = [c for c in dict.fromkeys(cand) if c != me]
    return {"found": bool(cand), "candidates": cand,
            "note": "Нужен только для скриптов с не-stdlib зависимостями (per §1.3). "
                    "Запуск — через run_python_script с явным разрешением пользователя."}


def workspace_dir(root: str | None = None) -> str:
    return os.path.abspath(os.path.join(root or app_dir(), WORKSPACE_DIRNAME))


def ensure_layout(root: str | None = None) -> dict:
    """Создаёт каталоги портативного пакета. Идемпотентно; пишет только внутри root."""
    root = os.path.abspath(root or app_dir())
    made = []
    paths = {}
    for key, rel in (("workspace", WORKSPACE_DIRNAME),
                     ("tools", os.path.join(WORKSPACE_DIRNAME, TOOLS_DIRNAME)),
                     ("tools_draft", os.path.join(WORKSPACE_DIRNAME, DRAFT_DIRNAME)),
                     ("logs", LOGS_DIRNAME),
                     ("plugins", PLUGINS_DIRNAME),
                     ("vendor", os.path.join(PLUGINS_DIRNAME, VENDOR_DIRNAME))):
        p = os.path.join(root, rel)
        paths[key] = p
        if not os.path.isdir(p):
            try:
                os.makedirs(p, exist_ok=True)
                made.append(p)
            except OSError as ex:
                paths[key + "_error"] = f"{p}: {ex}"
    paths["db"] = os.path.join(root, DB_FILENAME)
    paths["config"] = os.path.join(root, CONFIG_FILENAME)
    paths["root"] = root
    paths["created"] = made
    return paths


def task_dir(task_id, root: str | None = None) -> str:
    """Каталог одноразовых инструментов/файлов задачи: workspace/tools/<task_id>/ (наша конвенция)."""
    safe = "".join(ch for ch in str(task_id) if ch.isalnum() or ch in "-_")[:64] or "default"
    return os.path.join(workspace_dir(root), TOOLS_DIRNAME, safe)


def is_safe_write(path: str, root: str | None = None) -> bool:
    """Разрешена ли запись: только внутри root (каталог exe/работы). Символьные ссылки — подозрительны."""
    root_a = os.path.abspath(root or app_dir())
    p = os.path.abspath(path)
    try:
        if os.path.islink(p):
            return False
    except OSError:
        pass
    try:
        # на Windows commonpath бросает ValueError для разных дисков (C: vs D:) = не наш корень
        return os.path.commonpath([p, root_a]) == root_a
    except ValueError:
        return False


def layout_report(root: str | None = None) -> str:
    """Одна строка для UI/агента: где что лежит и чем крутится."""
    py = bundled_python()
    lay = ensure_layout(root)
    return json.dumps({"app_dir": lay["root"], "python": py["kind"], "python_version": py["version"],
                       "workspace": lay["workspace"], "db": lay["db"],
                       "created_now": len(lay.get("created", []))}, ensure_ascii=False)


if __name__ == "__main__":
    print(layout_report())

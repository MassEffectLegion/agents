# -*- coding: utf-8 -*-
"""apply_c4_p6_v0917.py — 0.9.17 P6-бэк: навыки = КАТАЛОГ (skills/<name>/SKILL.md).

ТЗ 0.9.17 P6-бэк (ЦИКЛ-4, key_dsf4):
  * hive_agent/skills.py — ПЕРЕПИСАН отдельно (файл целиком, см. отчёт);
  * hive_agent/agent_loop.py — load_skill в ДВУХ точках: tools_allow-пересечение
    (~155) и _system_prompt() блок «# НАВЫК:» (~345): использовать meta['prompt']
    + meta['dir'] (путь к КАТАЛОГУ навыка); meta['path'] сохраняется (его читает UI);
  * agent_tab.py — 6 опциональных методов моста (контракт UI ЦИКЛ-3 §1.3):
    skills_dir, skill_read, skill_create_example, skill_add_dir, skill_delete,
    skills_dir_open + регистрация в _JS_METHODS;
  * agent_tab.py — поле каталога sk.dir в settings_view().skills.

Семантика (эталон v05_dev/apply_crlf_batch_v0917.py):
  bytes -> детект EOL -> LF-норм -> fail-closed (ВСЕ якоря РОВНО 1, иначе
  sys.exit(2) и файл НЕ тронут) -> replace -> возврат EOL -> .tmp -> os.replace.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# ============================= agent_loop.py ============================== #
# Точка 1 (~155): tools_allow-пересечение — запоминаем meta навыка (prompt+dir).
LOOP_T1_ANCHOR = (
    "                meta, _err = _skills.load_skill(_skill)\n"
    "                tow = [t for t in ((meta or {}).get(\"tools_allow\") or []) if t]\n"
)
LOOP_T1_REPL = (
    "                meta, _err = _skills.load_skill(_skill)\n"
    "                # 0.9.17 P6-бэк: навык = КАТАЛОГ (skills/<name>/SKILL.md) или\n"
    "                # legacy yaml; meta несёт prompt + dir (каталог навыка) + path.\n"
    "                self._skill_meta = meta or {}\n"
    "                tow = [t for t in ((meta or {}).get(\"tools_allow\") or []) if t]\n"
)

# Точка 2 (~345): _system_prompt() — блок «# НАВЫК:» + путь к каталогу навыка.
LOOP_T2_ANCHOR = (
    "                meta, err = _skills.load_skill(skill_name)\n"
    "                if meta and meta.get(\"prompt\"):\n"
    "                    text = text + \"\\n\\n# НАВЫК: \" + meta[\"name\"] + \"\\n\" + meta[\"prompt\"]\n"
    "                    self._emit(\"system_prompt\", id=\"skill:\" + meta[\"name\"],\n"
    "                               source=meta.get(\"path\", \"\"))\n"
)
LOOP_T2_REPL = (
    "                meta, err = _skills.load_skill(skill_name)\n"
    "                if meta and meta.get(\"prompt\"):\n"
    "                    # 0.9.17 P6-бэк: тело навыка = промпт (meta['prompt']); путь к\n"
    "                    # КАТАЛОГУ навыка (meta['dir']) добавляется в промпт — агент\n"
    "                    # знает, где лежат файлы навыка. meta['path'] сохранён (UI).\n"
    "                    _sk_dir = str(meta.get(\"dir\") or \"\").strip()\n"
    "                    text = text + \"\\n\\n# НАВЫК: \" + meta[\"name\"] + \"\\n\" + meta[\"prompt\"]\n"
    "                    if _sk_dir:\n"
    "                        text = text + (\"\\n\\n# КАТАЛОГ НАВЫКА: \" + _sk_dir +\n"
    "                                       \" (файлы навыка: SKILL.md и другие)\")\n"
    "                    self._emit(\"system_prompt\", id=\"skill:\" + meta[\"name\"],\n"
    "                               source=_sk_dir or meta.get(\"path\", \"\"))\n"
)

# =============================== agent_tab.py ============================= #
# sk.dir в settings_view().skills (контракт UI ЦИКЛ-3 §1.3).
TAB_VIEW_ANCHOR = (
    "        v = svc.get_view()\n"
    "        v[\"models\"][\"available\"] = _v05_models(self)\n"
)
TAB_VIEW_REPL = (
    "        v = svc.get_view()\n"
    "        # 0.9.17 P6-бэк: sk.dir — путь к КАТАЛОГУ навыка (контракт UI ЦИКЛ-3 §1.3).\n"
    "        # Навык-каталог (skills/<name>/SKILL.md) -> dir; legacy yaml -> каталог файла.\n"
    "        try:\n"
    "            from hive_agent import skills as _sk_p6\n"
    "            _sk_dirs = {}\n"
    "            for _s in (_sk_p6.list_skills(_p6_skills_hint(self)) or []):\n"
    "                if isinstance(_s, dict) and _s.get(\"name\"):\n"
    "                    _sk_dirs[_s[\"name\"]] = _s.get(\"dir\") or \"\"\n"
    "            for _row in (v.get(\"skills\") or []):\n"
    "                if isinstance(_row, dict) and not _row.get(\"dir\"):\n"
    "                    _row[\"dir\"] = _sk_dirs.get(_row.get(\"name\"), \"\")\n"
    "        except Exception:  # noqa: BLE001 — каталог навыков не должен ломать экран\n"
    "            pass\n"
    "        v[\"models\"][\"available\"] = _v05_models(self)\n"
)

# 6 методов моста + регистрация в _JS_METHODS.
TAB_FUNC_ANCHOR = (
    "    return res\n"
    "\n"
    "\n"
    "_JS_METHODS = {\n"
)
TAB_FUNC_NEW = (
    "# --------------------------------------------------------------------------- #\n"
    "# 0.9.17 P6-бэк (ЦИКЛ-4): КАТАЛОГ НАВЫКОВ — 6 опциональных методов моста.\n"
    "# Контракт UI ЦИКЛ-3 §1.3: UI вызывает их через skillsApi(name) с проверкой\n"
    "# typeof api()[name] === \"function\"; отсутствие метода не ломает вкладку.\n"
    "# Логика — в hive_agent/skills.py (каталог навыка = skills/<name>/SKILL.md).\n"
    "# --------------------------------------------------------------------------- #\n"
    "def _p6_skills_hint(self):\n"
    "    \"\"\"Каталог config.json = hint для пользовательских навыков (0.9.17 P6-бэк).\"\"\"\n"
    "    try:\n"
    "        d = _v05_cfg_dir(self)\n"
    "        if d:\n"
    "            return d\n"
    "    except Exception:  # noqa: BLE001\n"
    "        pass\n"
    "    try:\n"
    "        cp = str(getattr(self.svc, \"cfg_path\", \"\") or \"\")\n"
    "        if cp:\n"
    "            return os.path.dirname(cp) or None\n"
    "    except Exception:  # noqa: BLE001\n"
    "        pass\n"
    "    return None\n"
    "\n"
    "\n"
    "def _js_skills_dir(self):\n"
    "    \"\"\"0.9.17 P6-бэк: путь каталога навыков -> {ok, dir}.\"\"\"\n"
    "    try:\n"
    "        from hive_agent import skills as _sk\n"
    "        d = _sk.skills_root(_p6_skills_hint(self), create=True)\n"
    "        return {\"ok\": bool(d), \"dir\": d or \"\"}\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        return {\"ok\": False, \"dir\": \"\",\n"
    "                \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "\n"
    "\n"
    "def _js_skill_read(self, name=\"\"):\n"
    "    \"\"\"0.9.17 P6-бэк: read-only содержимое SKILL.md навыка -> {ok, path, text}.\"\"\"\n"
    "    try:\n"
    "        from hive_agent import skills as _sk\n"
    "        text, path, err = _sk.skill_read(str(name or \"\"), _p6_skills_hint(self))\n"
    "        if text is None:\n"
    "            return {\"ok\": False, \"path\": path or \"\", \"text\": \"\",\n"
    "                    \"error\": err or \"навык не найден\"}\n"
    "        return {\"ok\": True, \"path\": path, \"text\": text}\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        return {\"ok\": False, \"path\": \"\", \"text\": \"\",\n"
    "                \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "\n"
    "\n"
    "def _js_skill_create_example(self, kind=\"\"):\n"
    "    \"\"\"0.9.17 P6-бэк: создать пример навыка (security|doc_writer|postgres_expert).\"\"\"\n"
    "    try:\n"
    "        from hive_agent import skills as _sk\n"
    "        meta, err = _sk.create_example(str(kind or \"\"), _p6_skills_hint(self))\n"
    "        if not meta:\n"
    "            return {\"ok\": False, \"error\": err or \"пример не создан\"}\n"
    "        return {\"ok\": True, \"name\": meta.get(\"name\", \"\"),\n"
    "                \"dir\": meta.get(\"dir\", \"\")}\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        return {\"ok\": False, \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "\n"
    "\n"
    "def _js_skill_add_dir(self):\n"
    "    \"\"\"0.9.17 P6-бэк: выбрать каталог навыка (SKILL.md) и скопировать в skills/.\"\"\"\n"
    "    try:\n"
    "        import webview\n"
    "        win = webview.windows[0] if webview.windows else None\n"
    "        if win is None:\n"
    "            return {\"ok\": False, \"error\": \"нет окна\"}\n"
    "        res = win.create_file_dialog(_dialog_kind(\"FOLDER\"))\n"
    "        if isinstance(res, (list, tuple)):\n"
    "            src = str(res[0]) if res else \"\"\n"
    "        else:\n"
    "            src = str(res or \"\")\n"
    "        if not src:\n"
    "            return {\"ok\": False, \"error\": \"каталог не выбран\"}\n"
    "        from hive_agent import skills as _sk\n"
    "        meta, err = _sk.skill_add_dir(src, _p6_skills_hint(self))\n"
    "        if not meta:\n"
    "            return {\"ok\": False, \"error\": err or \"навык не добавлен\"}\n"
    "        return {\"ok\": True, \"name\": meta.get(\"name\", \"\"),\n"
    "                \"dir\": meta.get(\"dir\", \"\")}\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        return {\"ok\": False, \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "\n"
    "\n"
    "def _js_skill_delete(self, name=\"\"):\n"
    "    \"\"\"0.9.17 P6-бэк: удалить навык (каталог навыка или legacy yaml).\"\"\"\n"
    "    try:\n"
    "        from hive_agent import skills as _sk\n"
    "        ok, err = _sk.skill_delete(str(name or \"\"), _p6_skills_hint(self))\n"
    "        if not ok:\n"
    "            return {\"ok\": False, \"error\": err or \"навык не удалён\"}\n"
    "        return {\"ok\": True, \"name\": str(name or \"\")}\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        return {\"ok\": False, \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "\n"
    "\n"
    "def _js_skills_dir_open(self):\n"
    "    \"\"\"0.9.17 P6-бэк: открыть каталог навыков в проводнике ОС.\"\"\"\n"
    "    try:\n"
    "        from hive_agent import skills as _sk\n"
    "        d = _sk.skills_root(_p6_skills_hint(self), create=True)\n"
    "        if not d:\n"
    "            return {\"ok\": False, \"error\": \"каталог навыков недоступен\"}\n"
    "        try:\n"
    "            if hasattr(os, \"startfile\"):\n"
    "                os.startfile(d)  # noqa: S606 — Windows: открыть проводник\n"
    "            else:\n"
    "                import subprocess\n"
    "                subprocess.Popen([\"xdg-open\", d])\n"
    "        except Exception as e:  # noqa: BLE001\n"
    "            return {\"ok\": False, \"dir\": d,\n"
    "                    \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "        return {\"ok\": True, \"dir\": d}\n"
    "    except Exception as e:  # noqa: BLE001\n"
    "        return {\"ok\": False, \"error\": \"%s: %s\" % (type(e).__name__, e)}\n"
    "\n"
    "\n"
)
TAB_FUNC_REPL = TAB_FUNC_NEW + TAB_FUNC_ANCHOR

TAB_JS_ANCHOR = (
    "    # 0.9.3 (47aa6c4c, вариант B): НАВЫКИ — список/выбор/сброс\n"
    "    \"agent_skills_list\": _kg094_skills_list,   # 0.9.4 ФИКС-A\n"
    "    \"agent_skill_set\": _kg094_skill_set,   # 0.9.4 ФИКС-A\n"
    "}\n"
)
TAB_JS_REPL = (
    "    # 0.9.3 (47aa6c4c, вариант B): НАВЫКИ — список/выбор/сброс\n"
    "    \"agent_skills_list\": _kg094_skills_list,   # 0.9.4 ФИКС-A\n"
    "    \"agent_skill_set\": _kg094_skill_set,   # 0.9.4 ФИКС-A\n"
    "    # 0.9.17 P6-бэк (ЦИКЛ-4): КАТАЛОГ навыков — 6 опциональных методов моста\n"
    "    # (контракт UI ЦИКЛ-3 §1.3; UI вызывает через skillsApi() с typeof-guard)\n"
    "    \"skills_dir\": _js_skills_dir,\n"
    "    \"skill_read\": _js_skill_read,\n"
    "    \"skill_create_example\": _js_skill_create_example,\n"
    "    \"skill_add_dir\": _js_skill_add_dir,\n"
    "    \"skill_delete\": _js_skill_delete,\n"
    "    \"skills_dir_open\": _js_skills_dir_open,\n"
    "}\n"
)

HUNKS = [
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_T1_ANCHOR, LOOP_T1_REPL),
    (os.path.join("hive_agent", "agent_loop.py"), LOOP_T2_ANCHOR, LOOP_T2_REPL),
    (os.path.join("agent_tab.py"), TAB_VIEW_ANCHOR, TAB_VIEW_REPL),
    (os.path.join("agent_tab.py"), TAB_FUNC_ANCHOR, TAB_FUNC_REPL),
    (os.path.join("agent_tab.py"), TAB_JS_ANCHOR, TAB_JS_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(root=None):
    root = root or ROOT
    by_file = {}
    for rel, anchor, repl in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl))

    plans = []
    for rel, hunks in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % rel)
            return 2
        raw, eol, text = _read(path)
        for i, (anchor, repl) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n != 1:
                print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)" % (rel, i, n))
                return 2
        plans.append((rel, path, eol, text, hunks))

    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(hunks),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK P6-backend applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())

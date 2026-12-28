# -*- coding: utf-8 -*-
"""test_098_s4s5.py — каноничный тест 0.9.8 (0b330c39): S4 модель воркеров на
всех уровнях + S5 custom_names, поверх kg_level_opts.norm + kg_swarm_v3.

v2: кейс coordinator-on-basic НИЖЕ оправдан фактическим поведением norm
(norm_0.9.7 БЕЗУСЛОВНО хранит все models.* — ФИЛЬТРАЦИЯ ролей в UI/dispatcher,
не в norm; мои патчи это поведение не меняли).

Запуск: python -B test_098_s4s5.py  (из каталога релиза)"""
import json
import os
import sqlite3
import sys
import tempfile

here = os.path.dirname(os.path.abspath(__file__))
for cand in (os.path.join(here, "..", "m2"), os.path.join(here, "..", "v05_dev"), here):
    if os.path.isdir(cand):
        sys.path.insert(0, os.path.abspath(cand))

import kg_level_opts as klo  # noqa: E402

RES = []


def check(name, cond, extra=""):
    RES.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if not extra else "  | " + str(extra)[:180]))


# --- S4: модель воркеров на ВСЕХ уровнях ---
for lv, cnt in (("basic", 2), ("mid", 4), ("high", 4)):
    o = klo.norm_level_opts(lv, {"models": {"agent": "m", "worker": "w-%s" % lv},
                                 "workers": {"enabled": True, "count": cnt}})
    check("S4 %s: models.worker сохранён" % lv,
          o.get("models", {}).get("worker") == "w-%s" % lv, json.dumps(o.get("models")))
    check("S4 %s: workers count=%d" % (lv, cnt),
          o.get("workers", {}).get("count") == cnt, json.dumps(o.get("workers")))

# normal-поведение norm (0.9.7, мои патчи НЕ меняли): models.* сохраняются
# безусловно; роли фильтруются UI/dispatcher по уровню.
o = klo.norm_level_opts("basic", {"models": {"coordinator": "c"}})
check("S4: norm хранит coordinator безусловно (как 0.9.7; UI basic его не показывает)",
      o.get("models", {}).get("coordinator") == "c", json.dumps(o.get("models")))

# --- S5: custom_names ---
o = klo.norm_level_opts("high", {"custom_names": {"agent": "ГЕРОЙ"}})
check("S5: custom_names dict -> out", o.get("custom_names") == {"agent": "ГЕРОЙ"},
      json.dumps(o.get("custom_names")))
o = klo.norm_level_opts("mid", {"custom_names": "МАСТЕР"})
check("S5: строка -> {agent: имя}", o.get("custom_names") == {"agent": "МАСТЕР"})
o = klo.norm_level_opts("high", {"custom_names": "  "})
check("S5: пустое -> нет ключа", "custom_names" not in o)

# --- S5: subteam_spawn с именем (живая временная БД) ---
from kg_swarm_v3 import SwarmV3, subteam_spawn  # noqa: E402

tmp = tempfile.mkdtemp(prefix="t098_s5_")
sw = SwarmV3(os.path.join(tmp, "workers.sqlite"))
ids = subteam_spawn(sw, main_task_id=1, size=3, prompt="T", models={"agent": "m"},
                    mode="parallel", custom_names={"agent": "СТАРА"})
con = sqlite3.connect(os.path.join(tmp, "workers.sqlite"))
con.row_factory = sqlite3.Row
titles = [r["title"] for r in con.execute("SELECT title FROM task_queue WHERE parent_task_id=1 ORDER BY id")]
con.close()
check("S5: executor titled СТАРА", any(t.startswith("СТАРА") for t in titles), str(titles))
check("S5: coordinator ALPHA (НАТО)", any(t.startswith("ALPHA") for t in titles), str(titles))
check("S5: reviewer ECHO (НАТО)", any(t.startswith("ECHO") for t in titles), str(titles))

# без custom_names -> чистое НАТО
ids2 = subteam_spawn(sw, main_task_id=2, size=3, prompt="T", models={"agent": "m"},
                     mode="parallel")
con = sqlite3.connect(os.path.join(tmp, "workers.sqlite"))
con.row_factory = sqlite3.Row
titles2 = [r["title"] for r in con.execute("SELECT title FROM task_queue WHERE parent_task_id=2 ORDER BY id")]
con.close()
check("S5: без имён -> BRAVO (НАТО как раньше)",
      any(t.startswith("BRAVO") for t in titles2), str(titles2))

fails = [n for n, c in RES if not c]
print("\n[098 S4/S5 v2] RESULT: PASS=%d FAIL=%d" % (len(RES) - len(fails), len(fails)))
sys.exit(1 if fails else 0)

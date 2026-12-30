# -*- coding: utf-8 -*-
"""apply_p7_v0917.py — P7 (БАГ): agent.logic vs agent.task_mode.

Файл: agent_tab.py
Якорь (проверен file_read_chunked по 5ed01204_0916_work, 3724 стр., стр. 251-252):
    `                        _tm = ((dict(self.svc.cfg or {}).get("agent") or {}).get("task_mode")`
    `                               or "longlive")`

ROOT-CAUSE: UI пишет agent.logic / level_opts.logic, а читается только
agent.task_mode (дефолт "longlive") -> longlive-супервизор стартует ВСЕГДА.

FIX (канон = task_mode, config.py:52):
  tm = agent.get("task_mode") or level_opts.get("logic") or "longlive"
  level_opts берётся из ТОГО ЖЕ cfg (верхнеуровневая секция config.json,
  куда пишет UI). Путь не выдуман: cfg = dict(self.svc.cfg or {}).

UI-save часть (agent.js пишет task_mode) — зона key_qlm53, НЕ здесь.

Семантика fail-closed: anchor встречается РОВНО 1 раз, иначе sys.exit(2) БЕЗ
записи. Запись .tmp -> os.replace.

Запуск: python v05_dev/apply_p7_v0917.py [path\\to\\repo_root]
"""
import io
import os
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TARGET = os.path.join(REPO, "agent_tab.py")

A1 = (
    "                        _tm = ((dict(self.svc.cfg or {}).get(\"agent\") or {}).get(\"task_mode\")\n"
    "                               or \"longlive\")\n"
)
R1 = (
    "                        # 0.9.17 P7 (БАГ): UI пишет agent.logic / level_opts.logic,\n"
    "                        # а читался только agent.task_mode (дефолт \"longlive\") ->\n"
    "                        # longlive-супервизор стартовал ВСЕГДА. Канон = task_mode\n"
    "                        # (config.py:52); fallback — level_opts.logic из того же cfg.\n"
    "                        _cfg_p7 = dict(self.svc.cfg or {})\n"
    "                        _agent_p7 = _cfg_p7.get(\"agent\") or {}\n"
    "                        _lopts_p7 = _cfg_p7.get(\"level_opts\") or {}\n"
    "                        _tm = (_agent_p7.get(\"task_mode\")\n"
    "                               or _lopts_p7.get(\"logic\")\n"
    "                               or \"longlive\")\n"
)

HUNKS = [
    ("agent_tab.py:251 task_mode -> task_mode|level_opts.logic|longlive", A1, R1),
]


def main():
    if not os.path.isfile(TARGET):
        print("FAIL: target not found: %s" % TARGET)
        sys.exit(2)
    with io.open(TARGET, "r", encoding="utf-8") as f:
        src = f.read()

    for label, anchor, _rep in HUNKS:
        n = src.count(anchor)
        if n != 1:
            print("FAIL: anchor count=%d (need 1) for %s" % (n, label))
            print("      anchor head: %r" % anchor[:90])
            sys.exit(2)

    out = src
    for label, anchor, rep in HUNKS:
        out = out.replace(anchor, rep, 1)
        print("  hunk applied: %s" % label)

    tmp = TARGET + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.replace(tmp, TARGET)
    print("OK %s %d hunk(s) applied" % (os.path.basename(TARGET), len(HUNKS)))


if __name__ == "__main__":
    main()

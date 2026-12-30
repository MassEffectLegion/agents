# -*- coding: utf-8 -*-
"""apply_0919_fix5_gating.py — HIVE 0.9.19 FIX-5: allow_extra гейт (backend).

SPEC_0919_alfa.md §5 (P5): 3 механизма (mid-review, sub_team/рой, extra_team)
срабатывают по УРОВНЮ, игнорируя чекбокс задачи. FIX-5: явный флаг
level_opts.allow_extra («разрешить доп. воркеров/рой», default ВЫКЛ) гейтит
всё три механизма. UI-галочка — в apply_0919_fix5_ui (сабы).

Файлы:
  v05_dev/kg_level_opts.py   — norm_level_opts: out['allow_extra'] (basic->False)
  v05_dev/kg_dispatcher.py   — mid-review гейт, subagents_mode_for гейт,
                               _s5b_spawn_extra гейт (raw-чтение level_opts)

Читаем raw level_opts (не norm): norm может уронить allow_extra.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _apply0919_lib import main_entry  # noqa: E402

# ============================================ v05_dev/kg_level_opts.py =====
KLO_REL = "v05_dev/kg_level_opts.py"

KLO_ANCHOR = (
    "    py = raw.get(\"prompts_yaml\")\n"
    "    if py is not None and not isinstance(py, str):\n"
    "        py = _as_str(py)\n"
    "    out[\"prompts_yaml\"] = (py or None)\n"
    "\n"
    "    return out\n"
)

KLO_REPL = (
    "    py = raw.get(\"prompts_yaml\")\n"
    "    if py is not None and not isinstance(py, str):\n"
    "        py = _as_str(py)\n"
    "    out[\"prompts_yaml\"] = (py or None)\n"
    "    # 0.9.19 FIX-5 (SPEC §5): allow_extra — гейт доп. механизмов (mid-review/\n"
    "    # sub_team/extra_team). basic -> всегда False (1 агент, доп. нет).\n"
    "    out[\"allow_extra\"] = _as_bool(raw.get(\"allow_extra\"), False) if lv != \"basic\" else False\n"
    "\n"
    "    return out\n"
)

KLO_DONE = "0.9.19 FIX-5 (SPEC §5)"

# ================================================== v05_dev/kg_dispatcher ===
KD_REL = "v05_dev/kg_dispatcher.py"

# hunk 1: mid-review гейт (L744)
KD_MID_ANCHOR = (
    "            if qm_b and cfg_task is not self.cfg and _w7_planned == 0:\n"
)
KD_MID_REPL = (
    "            # 0.9.19 FIX-5 (SPEC §5): mid-review гейтится allow_extra задачи\n"
    "            _ae_mid = _s5b_bool(_s5b_opts_raw(None, row.get(\"level_opts\")).get(\"allow_extra\"))\n"
    "            if qm_b and cfg_task is not self.cfg and _w7_planned == 0 and _ae_mid:\n"
)
KD_MID_DONE = "0.9.19 FIX-5 (SPEC §5): mid-review"

# hunk 2: subagents_mode_for гейт (L1329-1330)
KD_TEAM_ANCHOR = (
    "    if lv == \"high\":\n"
    "        if _s5b_bool(raw.get(\"sub_team\")):\n"
    "            return \"team\"\n"
    "        return \"workers\"\n"
)
KD_TEAM_REPL = (
    "    if lv == \"high\":\n"
    "        # 0.9.19 FIX-5 (SPEC §5): team гейтится allow_extra (raw)\n"
    "        if _s5b_bool(raw.get(\"sub_team\")) and _s5b_bool(raw.get(\"allow_extra\")):\n"
    "            return \"team\"\n"
    "        return \"workers\"\n"
)
KD_TEAM_DONE = "0.9.19 FIX-5 (SPEC §5): team"

# hunk 3: _s5b_spawn_extra гейт (L1425-1427)
KD_EXTRA_ANCHOR = (
    "        extra_cfg = opts.get(\"extra_team\") if isinstance(opts, dict) else None\n"
    "        if not (isinstance(extra_cfg, dict) and extra_cfg.get(\"enabled\")):\n"
    "            return None\n"
)
KD_EXTRA_REPL = (
    "        extra_cfg = opts.get(\"extra_team\") if isinstance(opts, dict) else None\n"
    "        # 0.9.19 FIX-5 (SPEC §5): extra_team гейтится allow_extra (raw из row)\n"
    "        _ae_x = _s5b_bool(_s5b_opts_raw(None, (row or {}).get(\"level_opts\")).get(\"allow_extra\"))\n"
    "        if not (isinstance(extra_cfg, dict) and extra_cfg.get(\"enabled\") and _ae_x):\n"
    "            return None\n"
)
KD_EXTRA_DONE = "0.9.19 FIX-5 (SPEC §5): extra_team"

HUNKS = [
    (KLO_REL, KLO_ANCHOR, KLO_REPL, KLO_DONE),
    (KD_REL, KD_MID_ANCHOR, KD_MID_REPL, KD_MID_DONE),
    (KD_REL, KD_TEAM_ANCHOR, KD_TEAM_REPL, KD_TEAM_DONE),
    (KD_REL, KD_EXTRA_ANCHOR, KD_EXTRA_REPL, KD_EXTRA_DONE),
]

main_entry("FIX-5-GATING", HUNKS)

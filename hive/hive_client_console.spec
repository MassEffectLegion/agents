# -*- mode: python ; coding: utf-8 -*-
# 0.9.3 (70278415): канон 0.8.4 git_stage (renamed beechat->hive);
# GUI-стек webview/winforms/edgechromium (port P0 alfa 4736a782);
# s4_budget/s4_pricing/s4_usage_task_migration из v05_dev (199251a8).
# 0.9.16 (2812897a): R1 (senior) — ЯВНАЯ строка datas для hive_agent/schema.sql,
#   чтобы fallback exe_dir/hive_agent/schema.sql (P1-FIX-2) был жив в сборке.
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = ['api_core', 'agent_tab', 'hive_agent', 'hive_agent.agent_loop',
    'hive_agent.config', 'hive_agent.store', 'hive_agent.path_guard', 'hive_agent.rag',
    'hive_agent.tools', 'hive_agent.tools.file_tools', 'hive_agent.tools.run_python',
    'hive_agent.tools.postgres_tools', 'hive_agent.tools.db_api_tools',
    'hive_agent.tools.rag_tools', 'hive_agent.tools.ssh_tools',
    'hive_agent.tools.batch_tools', 'hive_agent.tools.notes_tools']
hiddenimports += collect_submodules('hive_agent')
hiddenimports += ['s4_budget', 's4_pricing', 's4_usage_task_migration']
hiddenimports += ['agent_api']   # 0.9.6 (d7152571 P0-2)
hiddenimports += ['hive_agent.longlive']   # 0.9.16 (2812897a P0-4): longlive-цикл
hiddenimports += ['webview', 'webview.platforms.winforms', 'webview.platforms.edgechromium',
    'pythonnet', 'clr']

a = Analysis(
    ['hive_client.py'],
    pathex=['v05_dev'],
    binaries=[],
    datas=[('ui', 'ui'), ('hive_agent', 'hive_agent'),
            ('hive_agent/schema.sql', 'hive_agent'),   # R1 (senior): schema.sql рядом с exe — fallback exe_dir/hive_agent/schema.sql
            ('v05_dev', 'v05_dev')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['unittest', 'pydoc'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='hive_client_console',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

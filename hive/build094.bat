@echo off
cd /d "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094"
echo === BUILD hive 0.9.4 START %DATE% %TIME% ===
"E:\df_agents\key_gemma\workspace\tools\199251a8\git_stage\beechat\.buildenv\Scripts\python.exe" -m PyInstaller --clean --noconfirm --distpath "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\dist094" --workpath "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\build094" hive_client.spec >> "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\build094.log" 2>&1
if errorlevel 1 goto :fail
"E:\df_agents\key_gemma\workspace\tools\199251a8\git_stage\beechat\.buildenv\Scripts\python.exe" -m PyInstaller --clean --noconfirm --distpath "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\dist094" --workpath "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\build094" hive_client_console.spec >> "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\build094.log" 2>&1
if errorlevel 1 goto :fail
echo BUILD OK >> "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\build094.log"
exit /b 0
:fail
echo BUILD FAIL >> "E:\df_agents\key_gemma\workspace\tools\70278415\staging_094\build094.log"
exit /b 1

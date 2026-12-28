@echo off
rem hive 0.9.7 build (d7152571): сборка из канона release\hive_v0.9.6 (APP_VERSION 0.9.7)
cd /d "E:\df_agents\key_gemma\release\hive_v0.9.6"
echo === BUILD hive 0.9.7 START %DATE% %TIME% ===
"E:\df_agents\key_gemma\workspace\tools\199251a8\git_stage\beechat\.buildenv\Scripts\python.exe" -m PyInstaller --clean --noconfirm --distpath "E:\df_agents\key_gemma\workspace\tools\d7152571\dist097" --workpath "E:\df_agents\key_gemma\workspace\tools\d7152571\build097" hive_client.spec >> "E:\df_agents\key_gemma\workspace\tools\d7152571\build097.log" 2>&1
if errorlevel 1 goto :fail
"E:\df_agents\key_gemma\workspace\tools\199251a8\git_stage\beechat\.buildenv\Scripts\python.exe" -m PyInstaller --clean --noconfirm --distpath "E:\df_agents\key_gemma\workspace\tools\d7152571\dist097" --workpath "E:\df_agents\key_gemma\workspace\tools\d7152571\build097" hive_client_console.spec >> "E:\df_agents\key_gemma\workspace\tools\d7152571\build097.log" 2>&1
if errorlevel 1 goto :fail
echo BUILD OK >> "E:\df_agents\key_gemma\workspace\tools\d7152571\build097.log"
exit /b 0
:fail
echo BUILD FAIL >> "E:\df_agents\key_gemma\workspace\tools\d7152571\build097.log"
exit /b 1

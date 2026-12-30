@echo off
rem ============================================================================
rem hive build — ЕДИНСТВЕННЫЙ вход сборки (0.9.15).
rem P2-2 (ревью qwen4-max): 3 гейта compileall -> js_gate -> PyInstaller.
rem REST#21 FIX (alfa): синтаксис cmd переписан robust-формой —
rem   (1) без кавычек вокруг %WORKDIR% (хвостовой backslash убивал строку:
rem       "E:\...\work\" = escaped quote -> compileall "Can't list" + ложный PASS гейта);
rem   (2) без вложенных скобок и & в if-блоках (cmd: нескорошенные () в тексте
rem       echo закрывали блок -> хвост "goto :fail" выполнялся БЕСУСЛОВНО -> rc 255).
rem   Гейты теперь: if errorlevel N goto :label (одна строка, без блока).
rem ВАЖНО: .bat ОБЯЗАН лежать в КОРНЕ work-дерева. cd /d в корень уже сделан.
rem Результат: %WORKDIR%dist\hive_client.exe + hive_client_console.exe
rem ============================================================================
setlocal
set WORKDIR=%~dp0
cd /d "%WORKDIR%"

if not exist hive_client.py (
  echo FAIL: hive_client.py не найден в WORKDIR — .bat не в корне дерева
  exit /b 2
)
if not exist hive_client.spec (
  echo FAIL: hive_client.spec не найден
  exit /b 2
)

for /f "tokens=*" %%V in ('python -c "import re;print(re.search(r'APP_VERSION\s*=\s*.([0-9.]+).', open('hive_client.py',encoding='utf-8').read()).group(1))"') do set VER=%%V

set LOG=%WORKDIR%build.log
echo === BUILD hive %VER% START %DATE% %TIME% === > "%LOG%"
echo WORKDIR=%WORKDIR% VER=%VER% >> "%LOG%"
python -c "import sys;print(sys.executable)" >> "%LOG%" 2>&1
python -c "import PyInstaller;print('PyInstaller',PyInstaller.__version__)" >> "%LOG%" 2>&1

echo [gate 1/3] compileall >> "%LOG%"
python -m compileall -q . >> "%LOG%" 2>&1
if errorlevel 1 goto fail_compileall

echo [gate 2/3] js_gate >> "%LOG%"
python js_gate.py >> "%LOG%" 2>&1
if errorlevel 1 goto fail_jsgate

echo [3/3] PyInstaller >> "%LOG%"
python -m PyInstaller --clean --noconfirm --distpath "%WORKDIR%dist" --workpath "%WORKDIR%build_work" hive_client.spec >> "%LOG%" 2>&1
if errorlevel 1 goto fail_py_client
python -m PyInstaller --clean --noconfirm --distpath "%WORKDIR%dist" --workpath "%WORKDIR%build_work" hive_client_console.spec >> "%LOG%" 2>&1
if errorlevel 1 goto fail_py_console

echo BUILD OK %DATE% %TIME% >> "%LOG%"
echo.
echo === BUILD hive %VER% OK ===
dir /b "%WORKDIR%dist"
exit /b 0

:fail_compileall
echo FAIL: compileall — см. build.log >> "%LOG%"
goto common_fail
:fail_jsgate
echo FAIL: js_gate JS syntax error — см. build.log >> "%LOG%"
goto common_fail
:fail_py_client
echo FAIL: PyInstaller hive_client.spec — см. build.log >> "%LOG%"
goto common_fail
:fail_py_console
echo FAIL: PyInstaller hive_client_console.spec — см. build.log >> "%LOG%"
goto common_fail
:common_fail
echo BUILD FAIL %DATE% %TIME% >> "%LOG%"
echo.
echo === BUILD hive FAIL — см. build.log ===
exit /b 1

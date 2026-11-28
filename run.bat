@echo off
rem Запуск бота: создаёт venv, ставит зависимости, запускает бота.
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"

set "PY=python"
where py >nul 2>nul && set "PY=py -3"

if not exist ".venv\Scripts\python.exe" (
    echo [job-bot] Создаю виртуальное окружение .venv ...
    %PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" || (
        echo [job-bot] Нужен Python 3.12 или новее.
        pause
        exit /b 1
    )
    %PY% -m venv .venv || (pause & exit /b 1)
)

echo [job-bot] Устанавливаю зависимости ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || (pause & exit /b 1)

if not exist "config.yaml" copy /y "config.example.yaml" "config.yaml" >nul
if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo [job-bot] Создан файл .env — впишите BOT_TOKEN и ALLOWED_USER_IDS и запустите run.bat снова.
    pause
    exit /b 1
)

echo [job-bot] Запуск. Остановка — Ctrl+C.
".venv\Scripts\python.exe" -m jobbot.main
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" pause
exit /b %CODE%

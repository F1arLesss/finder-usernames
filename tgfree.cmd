@echo off
chcp 65001 >nul
pushd "%~dp0"
title tgfree - поиск свободных юзернеймов Telegram

if not exist ".venv\Scripts\python.exe" (
    echo.
    echo [ОШИБКА] Виртуальное окружение не найдено.
    echo Выполните один раз:
    echo     python -m venv .venv
    echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    popd
    pause
    exit /b 1
)

if "%~1"=="" (
    ".venv\Scripts\python.exe" -m tgfree
) else (
    ".venv\Scripts\python.exe" -m tgfree %*
)
set EXITCODE=%ERRORLEVEL%

if not "%EXITCODE%"=="0" (
    echo.
    echo [ОШИБКА] Команда завершилась с кодом %EXITCODE%.
)

popd
echo.
pause
exit /b %EXITCODE%

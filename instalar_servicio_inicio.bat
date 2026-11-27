@echo off
chcp 65001 >nul
echo =====================================================================
echo  ANALITIK SCANNER STATION - INSTALADOR DE SERVICIO 24/7 EN WINDOWS
echo =====================================================================
echo Configurando para ejecutarse en segundo plano siempre que se prenda la PC...
echo.

cd /d "%~dp0"

REM 1. Verificar si existe el ejecutable compilado o el script python
set EXE_PATH=%~dp0dist\scanner_sync.exe
if not exist "%EXE_PATH%" (
    set EXE_PATH=%~dp0scripts\scanner_sync.py
)

echo Ruta del ejecutable/servicio detectada:
echo "%EXE_PATH%"
echo.

REM 2. Registrar en Registro de Windows HKCU\Run
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "AnalitikScannerManager" /t REG_SZ /d "\"%EXE_PATH%\"" /f >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    echo [OK] Registro HKCU\Run configurado exitosamente.
) else (
    echo [AVISO] No se pudo escribir en HKCU\Run.
)

REM 3. Crear script VBScript en Carpeta Startup (100%% silencioso, sin consola negra)
set STARTUP_FOLDER=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup
if exist "%STARTUP_FOLDER%" (
    echo Set WshShell = CreateObject("WScript.Shell") > "%STARTUP_FOLDER%\AnalitikScannerStation.vbs"
    echo WshShell.Run """%EXE_PATH%""", 0, False >> "%STARTUP_FOLDER%\AnalitikScannerStation.vbs"
    echo [OK] Lanzador silencioso creado en Startup de Windows:
    echo      "%STARTUP_FOLDER%\AnalitikScannerStation.vbs"
)

REM 4. Crear tarea programada en Programador de Tareas
schtasks /Create /TN "AnalitikScannerStation" /TR "\"%EXE_PATH%\"" /SC ONLOGON /RL HIGHEST /F >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    echo [OK] Tarea de inicio automático con privilegios altos registrada en schtasks.
)

echo.
echo =====================================================================
echo  CONFIGURACIÓN COMPLETADA CON ÉXITO
echo  El servicio estará activo de forma continua 24/7 al encender la PC.
echo =====================================================================
pause

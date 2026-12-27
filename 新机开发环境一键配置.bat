@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "APP=%ROOT%\app"
set "PYTHONUTF8=1"

echo ==================================================================
echo   MeshKit AI — 新电脑开发环境一键恢复配置
echo ==================================================================
echo   当前项目目录: %ROOT%
echo.

set "PY="
if exist "%ROOT%\python\python.exe" set "PY=%ROOT%\python\python.exe"
if "%PY%"=="" (
    for /f "delims=" %%p in ('where python.exe 2^>nul') do (
        if "!PY!"=="" set "PY=%%p"
    )
)
if "%PY%"=="" (
    echo [错误] 未找到内置 python\python.exe 或系统 Python，请确认完整解压了迁移包。
    pause
    exit /b 1
)
echo [1/3] 已定位 Python: %PY%

echo [2/3] 正在自动注册 ANSYS 三端桥接插件（SpaceClaim / Mechanical / Fluent）...
"%PY%" "%APP%\setup_ansys_plugins.py" --root-dir "%ROOT%" --app-dir "%APP%"

echo.
echo [3/3] 正在自动配置本机免 Key AI 直连（Antigravity / DeepSeek Harness / Codex）...
"%PY%" "%APP%\setup_ai_integrations.py" --app-dir "%APP%"

echo.
echo ==================================================================
echo   全部配置完成！
echo   - 启动网页工作台：双击本目录 launch_meshkit.vbs
echo   - 重新生成安装包：在 PowerShell 运行 .\tools\build_installer.ps1
echo   - 继续用 AI 开发：在 Antigravity 中打开本目录 %ROOT% 即可
echo ==================================================================
pause

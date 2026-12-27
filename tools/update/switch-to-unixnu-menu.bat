@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ==========================================
echo  从澎湃(A槽)一键切回 UniXNU 启动菜单(B槽)
echo  平板请先关机，按住 电源键+音量下 进入 Fastboot 后连上电脑
echo ==========================================
echo.
set FB=
for %%F in (fastboot.exe) do if exist "%%~$PATH:F" set FB=%%~$PATH:F
if "%FB%"=="" (
  for %%P in ("C:\Program Files\Android\Android SDK\platform-tools\fastboot.exe"
              "C:\platform-tools\fastboot.exe"
              "%USERPROFILE%\platform-tools\fastboot.exe"
              "E:\platform-tools\fastboot.exe") do (
    if exist %%~P set FB=%%~P
  )
)
if "%FB%"=="" (
  echo [错误] 没找到 fastboot.exe，请把 platform-tools 放到本文件夹或加入 PATH。
  pause
  exit /b 1
)
echo 使用 fastboot: %FB%
"%FB%" devices
echo.
echo 确认设备已列出后按任意键切回 B 槽并重启到四选一菜单...
pause >nul
"%FB%" set_active b || goto :fail
"%FB%" reboot || goto :fail
echo.
echo 完成。开机后会出现四选一菜单：macOS / HyperOS / Recovery / Fastboot。
pause
exit /b 0
:fail
echo [失败] 切换未完成，请重新进入 Fastboot 重试。
pause
exit /b 1

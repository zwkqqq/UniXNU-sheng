@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ==========================================
echo  UniXNU-sheng 项目更新 - 一键刷入 boot_b
echo  把本文件和 boot-12gb.img 放在同一文件夹
echo  平板请切到 A 槽(澎湃)并进入 fastboot 后连上电脑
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
if not exist "%~dp0boot-12gb.img" (
  echo [错误] 本文件夹缺少 boot-12gb.img。
  pause
  exit /b 1
)
echo 使用 fastboot: %FB%
"%FB%" devices
echo.
echo 确认设备已列出后按任意键刷入 boot_b（不动 unixnu 数据和 A 槽澎湃）...
pause >nul
echo [1/3] 刷入 boot_b ...
"%FB%" flash boot_b "%~dp0boot-12gb.img" || goto :fail
echo [2/3] 切换到 B 槽 ...
"%FB%" set_active b || goto :fail
echo [3/3] 重启进入 macOS ...
"%FB%" reboot || goto :fail
echo.
echo 完成。如需回退，把旧版 boot-12gb.img 放回本文件夹重新双击即可。
pause
exit /b 0
:fail
echo [失败] 刷入未完成，平板仍可用旧 boot，请重试或回退。
pause
exit /b 1

#!/usr/bin/env python3
"""UniXNU-sheng project updater (runs inside macOS, no root required).

Checks the configured GitHub Release for a newer project boot image, honours the
macOS system HTTP/SOCKS proxy (or an explicit --proxy IP:PORT), downloads and
verifies the image, and stages a double-click flash script on the Desktop.

Because ShengUfs is intentionally read-only under macOS, writing boot_b must
happen from fastboot (PC) or the Android slot; this updater never touches any
block device. It only downloads, verifies, and prepares the one-click flasher.

Usage:
    /usr/local/bin/unixnu-update --notify
    /usr/local/bin/unixnu-update --proxy 192.168.1.10:7890 --notify
    /usr/local/bin/unixnu-update --check-only
"""
import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = os.environ.get('UNIXNU_UPDATE_REPO', 'zwkqqq/UniXNU-sheng')
MANIFEST_URL = f'https://github.com/{REPO}/releases/latest/download/manifest.json'
VERSION_FILE = Path('/Library/Application Support/UniXNU/VERSION')
SEED_FILE = Path('/Library/Application Support/UniXNU/SEED_SHA256')
APP_SUPPORT = Path.home() / 'Library/Application Support/UniXNU'
PENDING = APP_SUPPORT / 'pending'
DESKTOP = Path.home() / 'Desktop'
BOOT_NAME = 'boot-12gb.img'


def log(msg):
    print('unixnu-update:', msg, flush=True)


def notify(title, text):
    try:
        script = f'display notification "{text}" with title "{title}"'
        subprocess.run(['osascript', '-e', script], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass


def system_proxy():
    """Read macOS system proxy settings (works with Clash Verge / Surge / etc.)."""
    try:
        out = subprocess.check_output(['scutil', '--proxy'], text=True, timeout=5)
    except Exception:
        return None
    kv = {}
    for line in out.splitlines():
        if ' : ' in line:
            k, v = line.split(' : ', 1)
            kv[k.strip()] = v.strip()
    if kv.get('HTTPEnable') == '1' and kv.get('HTTPProxy') and kv.get('HTTPPort'):
        return f"{kv['HTTPProxy']}:{kv['HTTPPort']}"
    if kv.get('SOCKSEnable') == '1' and kv.get('SOCKSProxy') and kv.get('SOCKSPort'):
        return f"{kv['SOCKSProxy']}:{kv['SOCKSPort']}"
    return None


def make_opener(proxy):
    if not proxy:
        return urllib.request.build_opener()
    if '://' not in proxy:
        proxy = 'http://' + proxy
    log(f'using proxy {proxy}')
    return urllib.request.build_opener(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))


def fetch_json(opener, url, timeout=30):
    req = urllib.request.Request(url, headers={'User-Agent': 'UniXNU-sheng-updater/1.0'})
    with opener.open(req, timeout=timeout) as resp:
        return json.load(resp)


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with path.open('rb') as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def local_version():
    if VERSION_FILE.is_file():
        return VERSION_FILE.read_text().strip()
    return 'unknown'


def local_seed():
    if SEED_FILE.is_file():
        return SEED_FILE.read_text().strip()
    return None


def write_flasher(boot_path, version, manifest):
    """Stage a double-click Windows flasher plus instructions on the Desktop."""
    bat = r'''@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ==========================================
echo  UniXNU-sheng 项目更新 - 一键刷入 boot_b
echo  目标版本: %VERSION%
echo  当前平板请保持在 A 槽(澎湃)并进入 fastboot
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
echo 确认设备已列出后按任意键刷入 boot_b（不会动 unixnu 数据和 A 槽澎湃）...
pause >nul
echo [1/3] 刷入 boot_b ...
"%FB%" flash boot_b "%~dp0boot-12gb.img" || goto :fail
echo [2/3] 切换到 B 槽 ...
"%FB%" set_active b || goto :fail
echo [3/3] 重启进入 macOS ...
"%FB%" reboot || goto :fail
echo.
echo 完成。若新版起不来，把旧 boot-12gb.img 复制回本文件夹重新运行本脚本即可回退。
pause
exit /b 0
:fail
echo [失败] 刷入未完成，平板仍可用旧 boot，请重试或回退。
pause
exit /b 1
'''
    bat = bat.replace('%VERSION%', version)
    (DESKTOP / '刷入UniXNU更新.bat').write_text(bat, encoding='utf-8-sig')
    shutil.copy2(boot_path, DESKTOP / 'boot-12gb.img')
    note = (
        f'UniXNU-sheng 项目更新已就绪\n\n'
        f'新版本: {version}\n'
        f'镜像 sha256: {manifest.get("boot_sha256", "")}\n\n'
        f'使用方法（无需输入命令）：\n'
        f'1. 把桌面上的「刷入UniXNU更新.bat」和「boot-12gb.img」一起复制到 Windows 电脑。\n'
        f'2. 平板切回 A 槽（澎湃），进入 fastboot 并连上电脑。\n'
        f'3. 双击「刷入UniXNU更新.bat」，按提示回车即可。\n'
        f'4. 账户、文件、设置全部保留；unixnu 分区数据不动。\n\n'
        f'回退：把旧版 boot-12gb.img 放进同一文件夹重新双击即可。\n'
    )
    (DESKTOP / 'UniXNU更新说明.txt').write_text(note, encoding='utf-8')
    log('staged Desktop/刷入UniXNU更新.bat + boot-12gb.img + UniXNU更新说明.txt')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--proxy', help='HTTP/SOCKS proxy IP:PORT (default: read macOS system proxy)')
    ap.add_argument('--notify', action='store_true', help='show a macOS notification')
    ap.add_argument('--check-only', action='store_true')
    ap.add_argument('--force', action='store_true')
    args = ap.parse_args()

    proxy = args.proxy or system_proxy()
    opener = make_opener(proxy)
    try:
        manifest = fetch_json(opener, MANIFEST_URL)
    except Exception as exc:
        log(f'cannot reach release manifest: {exc}')
        if args.notify:
            notify('UniXNU 更新检查', f'无法连接更新服务器（{exc}）。请检查网络或代理端口。')
        return 2

    version = str(manifest.get('version', ''))
    cur = local_version()
    log(f'local={cur} latest={version}')
    if not version or (version == cur and not args.force):
        log('already up to date')
        if args.notify:
            notify('UniXNU 更新检查', f'当前已是最新项目版本 {cur}。')
        return 0

    seed = manifest.get('data_ramdisk_sha256')
    cur_seed = local_seed()
    if seed and cur_seed and seed != cur_seed:
        log(f'seed mismatch: local={cur_seed[:12]} release={seed[:12]}')
        if args.notify:
            notify('UniXNU 更新', '新版使用不同的 Data 种子，需要完整重刷而不是仅换 boot。')
        return 3
    if args.check_only:
        log(f'update available: {version} (use --notify to download)')
        if args.notify:
            notify('UniXNU 更新可用', f'发现新项目版本 {version}，点击菜单栏「检查项目更新」下载。')
        return 0

    url = manifest.get('download_url') or f'https://github.com/{REPO}/releases/latest/download/{BOOT_NAME}'
    PENDING.mkdir(parents=True, exist_ok=True)
    target = PENDING / BOOT_NAME
    expected = manifest.get('boot_sha256', '')
    log(f'downloading {url}')
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'UniXNU-sheng-updater/1.0'})
        with opener.open(req, timeout=600) as resp, target.open('wb') as f:
            shutil.copyfileobj(resp, f, 1024 * 1024)
    except Exception as exc:
        log(f'download failed: {exc}')
        if args.notify:
            notify('UniXNU 更新', f'下载失败：{exc}')
        return 4

    got = sha256_file(target)
    if expected and got.lower() != expected.lower():
        target.unlink(missing_ok=True)
        log(f'sha256 mismatch: got {got} expected {expected}')
        if args.notify:
            notify('UniXNU 更新', '校验失败，已删除损坏的下载文件，请重试。')
        return 5
    log(f'sha256 OK: {got}')
    write_flasher(target, version, manifest)
    if args.notify:
        notify('UniXNU 更新已就绪', f'{version} 已下载校验完成，桌面已生成一键刷入脚本。')
    return 0


if __name__ == '__main__':
    sys.exit(main())

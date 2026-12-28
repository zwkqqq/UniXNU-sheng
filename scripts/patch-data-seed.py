#!/usr/bin/env python3
"""Patch the packed macOS Data seed (data.dbr) used by the sheng boot payload.

The seed is what the kernel uses to create the fresh APFS Data volume on the
first "Initialize macOS Data" boot. It travels inside the boot image payload,
so it must be patched BEFORE the payload / boot images are built.

Changes written into the seed's /System/Volumes/Data template tree:
  * Time zone: /etc/localtime -> /var/db/timezone/localtime ->
    /usr/share/zoneinfo/Asia/Shanghai (Asia/Shanghai, UTC+8)
  * Accessibility Keyboard (com.apple.universalaccess virtualKeyboardOnOff)
    DISABLED by default (on-demand only); Input menu enabled in the menu bar
  * Per-login fixer/diagnostics (unixnu-postlogin): re-assert timezone +
    keyboard prefs as the user, bring ShengTabletUI up, write diagnostics to
    ~/Desktop/unixnu-autofix.txt
  * Simplified Chinese UI language (AppleLanguages=zh-CN, AppleLocale=zh_CN)
  * Gatekeeper / quarantine relaxations + app-launch diagnostics for third-party apps
  * Login window: keep auto-login (unixnu) and never lock on wake
    (autoLoginUserScreenLocked=false, showInputMenu=true)
  * Screensaver / display sleep: never ask for a password
    (askForPassword=0, askForPasswordDelay=0, user idleTime=0)
  * Simplified Chinese Pinyin input source enabled by default (SCIM.ITABC)
  * Virtual HID keyboard layout (1-1575-0 -> ANSI 40) so the kernel-backed
    ShengVkbdDevice is not blocked by KeyboardSetupAssistant
  * Optional ShengTabletUI.app + LaunchAgent (kernel HID soft keyboard,
    manual rotation, keyboard-cover auto-hide) baked into the Data seed
  * Optional unixnu-update LaunchAgent + VERSION / SEED_SHA256 files

The existing auto-login password record (/private/etc/kcpassword for
unixnu/password created by make-macos-data-seed.py --auto-login) is left
untouched, so first boot still logs in without any input.

Usage (run as root so on-disk owners stay correct):
    sudo python3 scripts/patch-data-seed.py ../UniXNU "$WORK_DIR/runtime/data.dbr" \
        "$WORK_DIR/runtime/inputs.json" \
        --tablet-ui "$WORK_DIR/tablet-ui-out" \
        --update-dir scripts/update \
        --version "v1.0.0+<commit>" --seed-sha256 "<sha>"
"""
import argparse
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TIMEZONE = 'Asia/Shanghai'
LANGUAGE = 'zh-CN'
LOCALE = 'zh_CN'
ZONEINFO_PATH = '/usr/share/zoneinfo/' + TIMEZONE
USER_TEMPLATE_GID = 20  # staff
LAB_USER = 'unixnu'
LAB_UID = 501

KEYBOARD_PREFS = {
    'virtualKeyboardOnOff': False,
    'virtualKeyboardMouseOption': 0,
    'virtualKeyboardHideUITransparencyLevel': 1.0,
    'dwellHideUIEnabled': False,
}
PINYIN_SOURCE = {
    'InputSourceKind': 'Keyboard Input Method',
    'KeyboardLayoutIdentifier': -1,
    'InputSourceID': 'com.apple.inputmethod.SCIM.ITABC',
}
# Every boot: force Asia/Shanghai + Accessibility Keyboard on, and leave a readable
# diagnostic report on the desktop so the table has visible evidence either way.
AUTOFIX_SCRIPT = r'''#!/bin/sh
# unixnu-autofix v2: boot-time timezone; keep system Accessibility Keyboard OFF, Input menu ON.
PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin
LOG=/Library/Logs/unixnu-autofix.log
U=/Users/unixnu
echo "== unixnu-autofix boot $(date) ==" >> "$LOG" 2>&1
/usr/sbin/systemsetup -settimezone Asia/Shanghai >> "$LOG" 2>&1
/usr/sbin/systemsetup -setusingnetworktime off >> "$LOG" 2>&1
/bin/ln -sfn /usr/share/zoneinfo/Asia/Shanghai /private/var/db/timezone/localtime
/bin/ln -sfn /usr/share/zoneinfo /private/var/db/timezone/zoneinfo
/bin/ln -sfn /var/db/timezone/localtime /private/etc/localtime
/usr/bin/defaults write /Library/Preferences/.GlobalPreferences AppleTimeZone -string Asia/Shanghai
/usr/bin/defaults write /Library/Preferences/.GlobalPreferences AppleLanguages -array zh-CN
/usr/bin/defaults write /Library/Preferences/.GlobalPreferences AppleLocale -string zh_CN
/usr/sbin/spctl --master-disable 2>/dev/null
/usr/bin/defaults write /Library/Preferences/com.apple.timezone.auto Active -bool false
/usr/bin/defaults write /var/db/timed/com.apple.timed TMAutomaticTimeZoneEnabled -bool false
/usr/bin/defaults write /var/db/timed/com.apple.timed TMTimeZone -string Asia/Shanghai
/usr/bin/defaults write /Library/Preferences/com.apple.TextInputMenu visible -bool true
echo "-- launchd bootstrap --" >> "$LOG" 2>&1
for UID_X in 501 0; do
  /bin/launchctl enable "gui/$UID_X/org.unixnu.sheng-tablet-ui" 2>>"$LOG"
  if ! /bin/launchctl print "gui/$UID_X/org.unixnu.sheng-tablet-ui" >/dev/null 2>&1; then
    /bin/launchctl bootstrap "gui/$UID_X" /Library/LaunchAgents/org.unixnu.sheng-tablet-ui.plist 2>>"$LOG"
  fi
done
CONSOLE=$(/usr/bin/stat -f %Su /dev/console 2>/dev/null || echo root)
# Never clobber the temporary LoginWindow Accessibility Keyboard while the
# LoginWindow (root) session is active; the Aqua instance turns it back off.
if [ "$CONSOLE" != "root" ]; then
  /usr/bin/defaults write /Library/Preferences/com.apple.universalaccess virtualKeyboardOnOff -bool false
  mkdir -p "$U/Library/Preferences" "$U/Library/Logs"
  /usr/bin/defaults write "$U/Library/Preferences/com.apple.universalaccess" virtualKeyboardOnOff -bool false
  /usr/bin/defaults write "$U/Library/Preferences/com.apple.TextInputMenu" visible -bool true
  /usr/bin/defaults write "$U/Library/Preferences/.GlobalPreferences" AppleTimeZone -string Asia/Shanghai
  /usr/bin/defaults write "$U/Library/Preferences/.GlobalPreferences" AppleLanguages -array zh-CN
  /usr/bin/defaults write "$U/Library/Preferences/.GlobalPreferences" AppleLocale -string zh_CN
  chown -R unixnu:staff "$U/Library/Preferences" "$U/Library/Logs"
fi
echo "-- boot state --" >> "$LOG" 2>&1
/bin/date >> "$LOG" 2>&1
/usr/sbin/systemsetup -gettimezone >> "$LOG" 2>&1
exit 0
'''
POSTLOGIN_SCRIPT = r'''#!/bin/sh
# unixnu-postlogin: user-session fix + diagnostics (runs as unixnu at login, via the
# org.unixnu.update / org.unixnu.postlogin LaunchAgent). Never blocks; always writes a report.
PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/usr/sbin
U=/Users/unixnu
LOG="$U/Library/Logs/unixnu-postlogin.log"
OUT="$U/Desktop/unixnu-autofix.txt"
LOCK=/tmp/unixnu-postlogin.lock
mkdir -p "$U/Library/Logs"
mkdir "$LOCK" 2>/dev/null || { sleep 8; mkdir "$LOCK" 2>/dev/null || exit 0; }
trap 'rmdir "$LOCK" 2>/dev/null' EXIT
{
echo "===== unixnu-postlogin $(date) uid=$(id -u) pid=$$ args=$* ====="
# Called with --notify from ShengTabletUI's "检查项目更新…" menu: report the
# published version as a notification, then continue with the session fix.
if [ "$1" = "--notify" ]; then
  M=$(curl -fsSL --connect-timeout 5 https://github.com/zwkqqq/UniXNU-sheng/releases/latest/download/manifest.txt 2>/dev/null | grep '^version=' | head -1)
  CUR=$(cat "/Library/Application Support/UniXNU/VERSION" 2>/dev/null)
  echo "update check: 已安装 ${CUR:-unknown}，线上 ${M:-无法连接（请检查 Wi-Fi）}"
  osascript -e "display notification \"已安装 ${CUR:-unknown}，线上 ${M:-无法连接}\" with title \"UniXNU 更新检查\"" 2>/dev/null
fi
# Ensure the tablet UI agent is bootstrapped in both Aqua and LoginWindow domains.
for UID_X in 501 0; do
  /bin/launchctl enable "gui/$UID_X/org.unixnu.sheng-tablet-ui" 2>/dev/null
  if ! /bin/launchctl print "gui/$UID_X/org.unixnu.sheng-tablet-ui" >/dev/null 2>&1; then
    /bin/launchctl bootstrap "gui/$UID_X" /Library/LaunchAgents/org.unixnu.sheng-tablet-ui.plist 2>/dev/null
  fi
done
# 1) user-level prefs: no persistent keyboard; input menu offers on-demand keyboard
defaults write /Library/Preferences/com.apple.universalaccess virtualKeyboardOnOff -bool false 2>&1
killall AssistiveControl 2>/dev/null
defaults write com.apple.universalaccess virtualKeyboardOnOff -bool false 2>&1
defaults write com.apple.TextInputMenu visible -bool true 2>&1
defaults write .GlobalPreferences AppleTimeZone -string Asia/Shanghai 2>&1
defaults write .GlobalPreferences AppleLanguages -array zh-CN 2>&1
defaults write .GlobalPreferences AppleLocale -string zh_CN 2>&1
# Best-effort third-party app launch fixes (the macOS 27.3 profile ships without AppSync)
/usr/sbin/spctl --master-disable 2>&1
xattr -dr com.apple.quarantine /Applications 2>/dev/null
# ShengTabletUI preferences: small edge capsule + double tap, no permanent keyboard
defaults write org.unixnu.sheng-tablet-ui KbdShowEdgeCapsule -bool true 2>&1
defaults write org.unixnu.sheng-tablet-ui KbdDoubleTapToShowEnabled -bool true 2>&1
defaults write org.unixnu.sheng-tablet-ui KbdSilenceOnExternalKeyboard -bool true 2>&1
defaults write org.unixnu.sheng-tablet-ui KbdAutoPopupEnabled -bool false 2>&1
sleep 1
killall cfprefsd 2>/dev/null
sleep 1
killall AssistiveControl 2>/dev/null
echo "-- prefs/timezone --"
date 2>&1
/usr/sbin/systemsetup -gettimezone 2>&1
ls -l /etc/localtime /private/var/db/timezone/localtime 2>&1
defaults read com.apple.universalaccess virtualKeyboardOnOff 2>&1
defaults read com.apple.TextInputMenu visible 2>&1
defaults read .GlobalPreferences AppleTimeZone 2>&1
defaults read .GlobalPreferences AppleLanguages 2>&1
defaults read .GlobalPreferences AppleLocale 2>&1
spctl --status 2>&1
# 2) bring ShengTabletUI up and inspect it
echo "-- launch ShengTabletUI --"
launchctl list 2>&1 | grep -i unixnu
launchctl kickstart -k "gui/$(id -u)/org.unixnu.sheng-tablet-ui" 2>&1
sleep 3
pgrep -lf ShengTabletUI 2>&1
open -a /Applications/ShengTabletUI.app 2>&1
sleep 3
pgrep -lf ShengTabletUI 2>&1
echo "-- launch agent plists present --"
ls -la /Library/LaunchAgents/org.unixnu.sheng-tablet-ui.plist /Library/LaunchAgents/org.unixnu.update.plist 2>&1
echo "-- app bundle --"
ls -la /Applications/ShengTabletUI.app/Contents/MacOS/ 2>&1
ls -la /Applications/ShengTabletUI.app/Contents/ 2>&1
codesign -dv --verbose=2 /Applications/ShengTabletUI.app 2>&1
spctl -a -vv /Applications/ShengTabletUI.app 2>&1
echo "-- tablet ui log --"
ls -la "$U/Library/Logs/ShengTabletUI.log" /tmp/sheng-tablet-ui.log /tmp/sheng-tablet-ui.err 2>&1
tail -n 40 "$U/Library/Logs/ShengTabletUI.log" 2>&1
echo "-- launchctl print --"
launchctl print "gui/$(id -u)/org.unixnu.sheng-tablet-ui" 2>&1 | head -n 45
echo "-- launchctl print system postlogin --"
launchctl print "system/org.unixnu.autofix" 2>&1 | head -n 12
echo "-- crash reports --"
ls -lat "$U/Library/Logs/DiagnosticReports" 2>&1 | head -n 12
ls -lat /Library/Logs/DiagnosticReports 2>&1 | head -n 12
for f in "$U/Library/Logs/DiagnosticReports"/ShengTabletUI* /Library/Logs/DiagnosticReports/ShengTabletUI*; do
  if [ -f "$f" ]; then echo "== $f"; head -n 45 "$f"; fi
done
echo "-- app launch / AMFI / Gatekeeper log --"
log show --last 5m --style compact --predicate 'eventMessage CONTAINS "AMFI" OR eventMessage CONTAINS "Gatekeeper" OR eventMessage CONTAINS "code signature" OR eventMessage CONTAINS "not opened"' 2>&1 | tail -n 40
echo "-- system log --"
log show --last 3m --style compact --predicate 'process == "ShengTabletUI" OR eventMessage CONTAINS "ShengTabletUI" OR (process == "launchd" AND eventMessage CONTAINS "org.unixnu")' 2>&1 | tail -n 70
echo "-- hid --"
ioreg -l -w0 2>&1 | grep -i -E "ShengVkbd|ShengHid|ShengAls" | head -n 8
echo "===== done $(date) ====="
} >> "$LOG" 2>&1
cp -f "$LOG" "$OUT" 2>/dev/null
chmod 644 "$OUT" 2>/dev/null
exit 0
'''
POSTLOGIN_PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>org.unixnu.postlogin</string>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/sh</string>
		<string>/usr/local/bin/unixnu-postlogin</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>LimitLoadToSessionType</key>
	<array>
		<string>Aqua</string>
	</array>
	<key>ProcessType</key>
	<string>Interactive</string>
</dict>
</plist>
'''
AUTOFIX_DAEMON = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>org.unixnu.autofix</string>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/sh</string>
		<string>/usr/local/bin/unixnu-autofix</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>StartInterval</key>
	<integer>60</integer>
	<key>ProcessType</key>
	<string>Background</string>
	<key>StandardOutPath</key>
	<string>/Library/Logs/unixnu-autofix.out</string>
	<key>StandardErrorPath</key>
	<string>/Library/Logs/unixnu-autofix.err</string>
</dict>
</plist>
'''


def log(msg):
    print('patch-data-seed:', msg, flush=True)


def merge_plist(path, values, uid=None, gid=None, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.is_file()
    data = plistlib.loads(path.read_bytes()) if existed else {}
    data.update(values)
    path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))
    if os.geteuid() == 0 and uid is not None and gid is not None:
        os.chown(path, uid, gid)
    os.chmod(path, mode)
    log(f'{"updated" if existed else "created"} {path} keys={sorted(values)}')


def replace_symlink(path, target):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    os.symlink(target, path)
    if os.geteuid() == 0:
        try:
            os.lchown(path, 0, 0)
        except OSError:
            pass
    log(f'symlink {path} -> {target}')


def install_file(src, dst, mode=0o644, root=True):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    os.chmod(dst, mode)
    if root:
        os.chown(dst, 0, 0)
    log(f'installed {dst.name} -> {dst}')


def install_tree(src, dst, root=True):
    shutil.copytree(src, dst, dirs_exist_ok=True)
    if root:
        for p in [dst] + list(dst.rglob('*')):
            try:
                os.chown(p, 0, 0)
            except OSError:
                pass
    log(f'installed {src.name} -> {dst}')


def enable_pinyin(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = plistlib.loads(path.read_bytes()) if path.is_file() else {}
    enabled = list(data.get('AppleEnabledInputSources') or [])
    if not any(x.get('InputSourceID') == PINYIN_SOURCE['InputSourceID'] for x in enabled):
        enabled.append(dict(PINYIN_SOURCE))
    data['AppleEnabledInputSources'] = enabled
    data['AppleSelectedInputSources'] = [dict(PINYIN_SOURCE)]
    path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))
    log(f'pinyin enabled in {path}')


def patch_tree(mount, tablet_ui=None, update_dir=None, version='', root=True):
    # 1. Time zone -> Asia/Shanghai (UTC+8)
    replace_symlink(mount / 'private/etc/localtime', '/var/db/timezone/localtime')
    replace_symlink(mount / 'private/var/db/timezone/localtime', ZONEINFO_PATH)
    replace_symlink(mount / 'private/var/db/timezone/zoneinfo', '/usr/share/zoneinfo')
    merge_plist(mount / 'Library/Preferences/.GlobalPreferences.plist',
                {'AppleTimeZone': TIMEZONE, 'AppleLanguages': [LANGUAGE],
                 'AppleLocale': LOCALE, 'AppleMeasurementUnits': 'Centimeters',
                 'AppleTemperatureUnit': 'Celsius'}, 0, 0)
    merge_plist(mount / 'Library/Preferences/com.apple.timezone.auto.plist',
                {'Active': False}, 0, 0)
    merge_plist(mount / 'private/var/db/timed/com.apple.timed.plist', {
        'TMAutomaticTimeZoneEnabled': False,
        'TMTimeZone': TIMEZONE,
    }, 0, 0)

    # 2. Accessibility keyboard OFF by default (on-demand only) + Input menu in the menu bar
    merge_plist(mount / 'Library/Preferences/com.apple.universalaccess.plist', KEYBOARD_PREFS)
    # World-writable so ShengTabletUI can temporarily enable the Accessibility Keyboard
    # for the LoginWindow password screen and switch it back off on unlock.
    if root:
        os.chmod(mount / 'Library/Preferences/com.apple.universalaccess.plist', 0o666)
    merge_plist(mount / 'Library/Preferences/com.apple.TextInputMenu.plist', {'visible': True})

    # 3. Login window: keep auto-login, never lock the session on wake
    merge_plist(mount / 'Library/Preferences/com.apple.loginwindow.plist', {
        'autoLoginUser': LAB_USER,
        'autoLoginUserScreenLocked': False,
        'showInputMenu': True,
    })

    # 4. System-wide screensaver / lock screen: never ask for a password
    merge_plist(mount / 'Library/Preferences/com.apple.screensaver.plist', {
        'askForPassword': 0,
        'askForPasswordDelay': 0,
    })

    # 5. Simplified Chinese Pinyin + virtual HID keyboard layout
    enable_pinyin(mount / 'Library/Preferences/com.apple.HIToolbox.plist')
    kbdtype = mount / 'Library/Preferences/com.apple.keyboardtype.plist'
    kbd_data = plistlib.loads(kbdtype.read_bytes()) if kbdtype.is_file() else {}
    kbd_map = dict(kbd_data.get('keyboardtype') or {})
    kbd_map['1-1575-0'] = 40
    kbd_data['keyboardtype'] = kbd_map
    kbdtype.write_bytes(plistlib.dumps(kbd_data, fmt=plistlib.FMT_BINARY))
    log('virtual HID keyboard layout 1-1575-0 -> ANSI 40')

    # 5b. Boot-time fixer: re-assert time zone + bootstrap GUI agents every minute
    #     and copy a diagnostic report to the desktop.
    for d in ('Library/LaunchDaemons', 'Library/LaunchAgents'):
        p = mount / d
        log(f'{d}: is_symlink={p.is_symlink()} target={os.readlink(p) if p.is_symlink() else "-"}')
    fix = mount / 'usr/local/bin/unixnu-autofix'
    fix.parent.mkdir(parents=True, exist_ok=True)
    fix.write_text(AUTOFIX_SCRIPT)
    os.chmod(fix, 0o755)
    if root:
        os.chown(fix, 0, 0)
    log('installed /usr/local/bin/unixnu-autofix')
    daemon = mount / 'Library/LaunchDaemons/org.unixnu.autofix.plist'
    daemon.parent.mkdir(parents=True, exist_ok=True)
    daemon.write_text(AUTOFIX_DAEMON)
    os.chmod(daemon, 0o644)
    if root:
        os.chown(daemon, 0, 0)
    log('installed /Library/LaunchDaemons/org.unixnu.autofix.plist')
    post = mount / 'usr/local/bin/unixnu-postlogin'
    post.write_text(POSTLOGIN_SCRIPT)
    os.chmod(post, 0o755)
    post_plist = mount / 'Library/LaunchAgents/org.unixnu.postlogin.plist'
    post_plist.write_text(POSTLOGIN_PLIST)
    os.chmod(post_plist, 0o644)
    if root:
        os.chown(post, 0, 0)
        os.chown(post_plist, 0, 0)
    log('installed /usr/local/bin/unixnu-postlogin + org.unixnu.postlogin.plist')

    # 6. User-level prefs for the unixnu account
    home = mount / 'Users' / LAB_USER
    if home.is_dir():
        prefs = home / 'Library/Preferences'
        merge_plist(prefs / '.GlobalPreferences.plist',
                    {'AppleTimeZone': TIMEZONE, 'AppleLanguages': [LANGUAGE],
                     'AppleLocale': LOCALE, 'AppleMeasurementUnits': 'Centimeters',
                     'AppleTemperatureUnit': 'Celsius'},
                    LAB_UID, USER_TEMPLATE_GID)
        merge_plist(prefs / 'com.apple.universalaccess.plist', KEYBOARD_PREFS,
                    LAB_UID, USER_TEMPLATE_GID)
        merge_plist(prefs / 'com.apple.TextInputMenu.plist', {'visible': True},
                    LAB_UID, USER_TEMPLATE_GID)
        merge_plist(prefs / 'com.apple.screensaver.plist', {
            'askForPassword': 0,
            'askForPasswordDelay': 0,
            'idleTime': 0,
        }, LAB_UID, USER_TEMPLATE_GID)
        merge_plist(prefs / 'com.apple.loginwindow.plist', {
            'showInputMenu': True,
        }, LAB_UID, USER_TEMPLATE_GID)
        enable_pinyin(prefs / 'com.apple.HIToolbox.plist')
        if root:
            os.chown(prefs / 'com.apple.HIToolbox.plist', LAB_UID, USER_TEMPLATE_GID)
    else:
        log(f'warning: Users/{LAB_USER} is not in the seed; skipped user prefs')

    # 7. Kernel-backed on-screen keyboard + rotation UI (PR #326)
    if tablet_ui is not None:
        app = tablet_ui / 'ShengTabletUI.app'
        if not app.is_dir():
            raise SystemExit(f'ShengTabletUI.app missing in {tablet_ui}')
        install_tree(app, mount / 'Applications/ShengTabletUI.app', root)
        install_file(tablet_ui / 'org.unixnu.sheng-tablet-ui.plist',
                     mount / 'Library/LaunchAgents/org.unixnu.sheng-tablet-ui.plist', 0o644, root)
        for probe in sorted((tablet_ui / 'bin').glob('*')):
            install_file(probe, mount / 'usr/local/bin' / probe.name, 0o755, root)

    # 8. Project updater (checks GitHub Release, honours system proxy)
    if update_dir is not None:
        # Route 2: /usr/local/bin/unixnu-update is invoked with --notify from
        # ShengTabletUI's update menu; point it at the postlogin helper (which
        # checks the latest Release manifest and posts a notification), and do
        # not install the legacy LaunchAgent so there is only one login item.
        upd = mount / 'usr/local/bin/unixnu-update'
        upd.write_text(POSTLOGIN_SCRIPT)
        os.chmod(upd, 0o755)
        if root:
            os.chown(upd, 0, 0)
        log('installed /usr/local/bin/unixnu-update (route-2 --notify check)')
        legacy = mount / 'Library/LaunchAgents/org.unixnu.update.plist'
        if legacy.exists():
            legacy.unlink()
        support = mount / 'Library/Application Support/UniXNU'
        support.mkdir(parents=True, exist_ok=True)
        (support / 'VERSION').write_text((version or 'unknown') + '\n')
        if root:
            os.chown(support, 0, 0)
            os.chown(support / 'VERSION', 0, 0)
        log(f'VERSION = {version or "unknown"}')


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    core = Path(sys.argv[1]).resolve()
    seed = Path(sys.argv[2]).resolve()
    inputs = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 and not sys.argv[3].startswith('--') else seed.parent / 'inputs.json'
    ap = argparse.ArgumentParser()
    ap.add_argument('--tablet-ui', help='directory produced by scripts/build-tablet-ui.py')
    ap.add_argument('--update-dir', help='directory containing unixnu-update.py and its LaunchAgent plist')
    ap.add_argument('--version', default='', help='project version string written to the Data seed')
    opts = ap.parse_args(sys.argv[4:] if len(sys.argv) > 3 and not sys.argv[3].startswith('--') else sys.argv[3:])
    tablet_ui = Path(opts.tablet_ui).resolve() if opts.tablet_ui else None
    update_dir = Path(opts.update_dir).resolve() if opts.update_dir else None
    sys.path.insert(0, str(core / 'drivers/DarwinBoot/Test'))
    import packed_ramdisk

    blob = seed.read_bytes()
    logical, extents = packed_ramdisk.regions(blob)
    log(f'{seed}: {len(blob)} bytes packed, {logical} bytes logical ({logical / 2**30:.2f} GiB), {len(extents)} extents')
    root = os.geteuid() == 0
    log(f'running as uid {os.geteuid()} (root={root})')

    with tempfile.TemporaryDirectory(prefix='patch-data-seed-', dir=str(seed.parent)) as td:
        raw = Path(td) / 'seed.raw'
        with raw.open('wb') as f:
            f.truncate(logical)
            for offset, data in extents:
                f.seek(offset)
                f.write(data)
        log(f'raw seed image: {raw.stat().st_size} bytes (sparse)')

        mount = Path(td) / 'mount'
        mount.mkdir()
        cmd = ['hdiutil', 'attach', '-imagekey', 'diskimage-class=CRawDiskImage',
               '-nobrowse', '-mountpoint', str(mount), '-plist', str(raw)]
        if not root:
            # Non-root: ignore on-disk owners so the mounted volume is writable.
            cmd[3:3] = ['-owners', 'off']
        attached = plistlib.loads(subprocess.check_output(cmd))
        device = attached['system-entities'][0]['dev-entry']
        log(f'attached {device} at {mount}')
        try:
            if not (mount / 'Library').is_dir() or not (mount / 'Users').is_dir():
                raise SystemExit('Data seed has no /Library or /Users; wrong image?')
            patch_tree(mount, tablet_ui=tablet_ui, update_dir=update_dir,
                       version=opts.version, root=root)
        finally:
            detached = subprocess.run(['hdiutil', 'detach', device], capture_output=True)
            if detached.returncode != 0:
                log(f'detach busy, forcing: {detached.stderr.decode(errors="replace").strip()}')
                subprocess.run(['hdiutil', 'detach', device, '-force'], check=True)
            else:
                log(f'detached {device}')

        with raw.open('rb') as f:
            head = f.read(4096)
        if len(head) < 4096 or head[32:36] != b'NXSB':
            raise SystemExit('The patched image is no longer an APFS container')

        packed = Path(td) / 'patched.dbr'
        if packed.exists():
            packed.unlink()
        meta = packed_ramdisk.pack(raw, packed)
        log(f'packed: {packed.stat().st_size} bytes, identity {meta.get("sha256", "")[:16]}')
        shutil.copyfile(packed, seed)

    new_sha = hashlib.sha256(seed.read_bytes()).hexdigest()
    log(f'new data.dbr sha256 {new_sha}')
    if inputs.is_file():
        try:
            doc = json.loads(inputs.read_text())
            entry = doc.get('inputs', {}).get('data_ramdisk')
            if isinstance(entry, dict) and 'sha256' in entry:
                entry['sha256'] = new_sha
                inputs.write_text(json.dumps(doc, indent=2) + '\n')
                log(f'updated {inputs} data_ramdisk sha256')
        except Exception as exc:  # noqa: BLE001
            log(f'warning: could not update {inputs}: {exc}')
    log('DONE')


if __name__ == '__main__':
    main()

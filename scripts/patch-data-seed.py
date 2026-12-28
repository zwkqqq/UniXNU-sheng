#!/usr/bin/env python3
"""Patch the packed macOS Data seed (data.dbr) used by the sheng boot payload.

The seed is what the kernel uses to create the fresh APFS Data volume on the
first "Initialize macOS Data" boot. It travels inside the boot image payload,
so it must be patched BEFORE the payload / boot images are built.

Changes written into the seed's /System/Volumes/Data template tree:
  * Time zone: /etc/localtime -> /var/db/timezone/localtime ->
    /usr/share/zoneinfo/Asia/Shanghai (Asia/Shanghai, UTC+8)
  * Accessibility Keyboard (com.apple.universalaccess virtualKeyboardOnOff)
    enabled both system-wide (login window) and for the unixnu user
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
ZONEINFO_PATH = '/usr/share/zoneinfo/' + TIMEZONE
USER_TEMPLATE_GID = 20  # staff
LAB_USER = 'unixnu'
LAB_UID = 501

KEYBOARD_PREFS = {
    'virtualKeyboardOnOff': True,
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
# unixnu-autofix: keep Asia/Shanghai time zone + Accessibility Keyboard enabled.
# Runs as root from /Library/LaunchDaemons/org.unixnu.autofix.plist on every boot.
PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin
LOG=/Library/Logs/unixnu-autofix.log
OUT=/Users/unixnu/Desktop/unixnu-autofix.txt
{
  echo "== unixnu-autofix $(date) =="
  /usr/sbin/systemsetup -settimezone Asia/Shanghai 2>&1 || true
  /bin/ln -sfn /var/db/timezone/localtime /private/etc/localtime 2>&1 || true
  /bin/ln -sfn /usr/share/zoneinfo/Asia/Shanghai /private/var/db/timezone/localtime 2>&1 || true
  /bin/ln -sfn /usr/share/zoneinfo /private/var/db/timezone/zoneinfo 2>&1 || true
  /usr/bin/defaults write /Library/Preferences/.GlobalPreferences AppleTimeZone -string Asia/Shanghai 2>&1 || true
  /usr/bin/defaults write /Library/Preferences/com.apple.timezone.auto Active -bool NO 2>&1 || true
  /bin/mkdir -p /var/db/timed 2>&1 || true
  /usr/bin/defaults write /var/db/timed/com.apple.timed TMAutomaticTimeZoneEnabled -bool NO 2>&1 || true
  /usr/bin/defaults write /var/db/timed/com.apple.timed TMTimeZone -string Asia/Shanghai 2>&1 || true

  /usr/bin/defaults write /Library/Preferences/com.apple.universalaccess virtualKeyboardOnOff -bool YES 2>&1 || true
  UID_U=$(/usr/bin/id -u unixnu 2>/dev/null || echo 501)
  HOME_U=/Users/unixnu
  /bin/mkdir -p "$HOME_U/Library/Preferences" 2>&1 || true
  /usr/bin/defaults write "$HOME_U/Library/Preferences/.GlobalPreferences" AppleTimeZone -string Asia/Shanghai 2>&1 || true
  /usr/bin/defaults write "$HOME_U/Library/Preferences/com.apple.universalaccess" virtualKeyboardOnOff -bool YES 2>&1 || true
  /usr/sbin/chown -R unixnu:staff "$HOME_U/Library/Preferences" 2>&1 || true

  /usr/bin/killall cfprefsd 2>/dev/null || true
  /bin/launchctl asuser "$UID_U" /usr/bin/killall -u unixnu cfprefsd 2>/dev/null || true

  echo "-- state after fix --"
  /bin/date 2>&1
  /usr/sbin/systemsetup -gettimezone 2>&1 || true
  /bin/ls -l /etc/localtime /private/var/db/timezone/localtime /private/var/db/timezone/zoneinfo 2>&1 || true
  /usr/bin/defaults read /Library/Preferences/.GlobalPreferences AppleTimeZone 2>&1 || true
  /usr/bin/defaults read /Library/Preferences/com.apple.universalaccess virtualKeyboardOnOff 2>&1 || true
  /usr/bin/defaults read "$HOME_U/Library/Preferences/com.apple.universalaccess" virtualKeyboardOnOff 2>&1 || true
  echo "-- ShengTabletUI --"
  /bin/ls -l /Applications/ShengTabletUI.app/Contents/MacOS/ShengTabletUI 2>&1 || true
  /usr/bin/pgrep -lf ShengTabletUI 2>&1 || true
  /bin/launchctl print "gui/$UID_U/org.unixnu.sheng-tablet-ui" 2>&1 | /usr/bin/head -n 30 || true
  /usr/bin/tail -n 20 /tmp/sheng-tablet-ui.log 2>&1 || true
} >> "$LOG" 2>&1
/bin/cp -f "$LOG" "$OUT" 2>/dev/null || true
/usr/sbin/chown unixnu:staff "$OUT" 2>/dev/null || true
/bin/chmod 644 "$OUT" 2>/dev/null || true
exit 0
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
                {'AppleTimeZone': TIMEZONE}, 0, 0)
    merge_plist(mount / 'Library/Preferences/com.apple.timezone.auto.plist',
                {'Active': False}, 0, 0)
    merge_plist(mount / 'private/var/db/timed/com.apple.timed.plist', {
        'TMAutomaticTimeZoneEnabled': False,
        'TMTimeZone': TIMEZONE,
    }, 0, 0)

    # 2. System-wide (login window) accessibility keyboard (fallback)
    merge_plist(mount / 'Library/Preferences/com.apple.universalaccess.plist', KEYBOARD_PREFS)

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

    # 5b. Boot-time fixer: re-assert time zone + Accessibility Keyboard every boot
    #     and copy a diagnostic report to the desktop.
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

    # 6. User-level prefs for the unixnu account
    home = mount / 'Users' / LAB_USER
    if home.is_dir():
        prefs = home / 'Library/Preferences'
        merge_plist(prefs / '.GlobalPreferences.plist',
                    {'AppleTimeZone': TIMEZONE},
                    LAB_UID, USER_TEMPLATE_GID)
        merge_plist(prefs / 'com.apple.universalaccess.plist', KEYBOARD_PREFS,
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
        install_file(update_dir / 'unixnu-update.py',
                     mount / 'usr/local/bin/unixnu-update', 0o755, root)
        install_file(update_dir / 'org.unixnu.update.plist',
                     mount / 'Library/LaunchAgents/org.unixnu.update.plist', 0o644, root)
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

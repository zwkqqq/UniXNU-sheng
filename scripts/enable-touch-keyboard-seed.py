#!/usr/bin/env python3
"""Enable macOS Accessibility Keyboard by default in a packed APFS Data seed (DBRDISK1).

Usage:
    python3 scripts/enable-touch-keyboard-seed.py ../UniXNU "$WORK_DIR/runtime/data.dbr"

Writes system-wide and user-level com.apple.universalaccess preferences so the
on-screen touch keyboard is available at the login window and in the desktop
session without a physical keyboard. Also disables the lock-screen password
prompt so a tablet with no keyboard can never be locked out. The APFS volume
UUID is preserved, so the kernel's bound Data identity stays valid.
"""
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def merge(path, values, uid=None, gid=None, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = plistlib.loads(path.read_bytes()) if path.exists() else {}
    data.update(values)
    path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))
    if uid is not None and gid is not None:
        os.chown(path, uid, gid)
    os.chmod(path, mode)
    print('pref', path, sorted(values))


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    core = Path(sys.argv[1]).resolve()
    seed = Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(core / 'drivers/DarwinBoot/Test'))
    import packed_ramdisk

    blob = seed.read_bytes()
    logical, extents = packed_ramdisk.regions(blob)
    with tempfile.TemporaryDirectory(prefix='touch-keyboard-', dir=seed.parent) as td:
        raw = Path(td) / 'seed.raw'
        with raw.open('wb') as f:
            f.truncate(logical)
            for offset, data in extents:
                f.seek(offset)
                f.write(data)
        mount = Path(td) / 'mount'
        mount.mkdir()
        attached = plistlib.loads(subprocess.check_output([
            'hdiutil', 'attach', '-imagekey', 'diskimage-class=CRawDiskImage',
            '-nobrowse', '-owners', 'off', '-mountpoint', str(mount), '-plist', str(raw),
        ]))
        device = attached['system-entities'][0]['dev-entry']
        try:
            if not (mount / 'Users').is_dir():
                sys.exit('Data seed has no /Users; wrong image?')
            # Login window / system-wide accessibility keyboard settings.
            merge(mount / 'Library/Preferences/com.apple.universalaccess.plist', {
                'virtualKeyboardOnOff': True,
                'virtualKeyboardMouseOption': 0,
                'virtualKeyboardHideUITransparencyLevel': 1.0,
                'dwellHideUIEnabled': False,
            })
            merge(mount / 'Library/Preferences/com.apple.loginwindow.plist', {
                'showInputMenu': True,
                'autoLoginUserScreenLocked': False,
            })
            merge(mount / 'Library/Preferences/com.apple.screensaver.plist', {
                'askForPassword': 0,
            })
            # Desktop session settings for the default lab account (uid 501).
            for name in ('unixnu', 'Monarch'):
                home = mount / 'Users' / name
                if not home.is_dir():
                    continue
                merge(home / 'Library/Preferences/com.apple.universalaccess.plist', {
                    'virtualKeyboardOnOff': True,
                    'virtualKeyboardMouseOption': 0,
                    'virtualKeyboardHideUITransparencyLevel': 1.0,
                    'dwellHideUIEnabled': False,
                }, uid=501, gid=20)
                merge(home / 'Library/Preferences/com.apple.screensaver.plist', {
                    'askForPassword': 0,
                    'idleTime': 0,
                }, uid=501, gid=20)
        finally:
            subprocess.run(['hdiutil', 'detach', device], check=True)
        if raw.read_bytes()[32:36] != b'NXSB':
            sys.exit('The edited image is no APFS container any more')
        packed = Path(td) / 'patched.dbr'
        packed_ramdisk.pack(raw, packed)
        packed.replace(seed)

    inputs = seed.parent / 'inputs.json'
    if inputs.is_file():
        try:
            doc = json.loads(inputs.read_text())
            entry = doc.get('data_ramdisk')
            if isinstance(entry, dict) and 'sha256' in entry:
                entry['sha256'] = hashlib.sha256(seed.read_bytes()).hexdigest()
                inputs.write_text(json.dumps(doc, indent=2) + '\n')
                print('updated inputs.json data_ramdisk sha256')
        except Exception as exc:
            print('warning: could not update inputs.json:', exc, file=sys.stderr)
    print('enabled Accessibility Keyboard in', seed)


if __name__ == '__main__':
    main()

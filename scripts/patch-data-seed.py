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

The existing auto-login password record (/private/etc/kcpassword for
unixnu/password created by make-macos-data-seed.py --auto-login) is left
untouched, so first boot still logs in without any input.

Usage (run as root so on-disk owners stay correct):
    sudo python3 scripts/patch-data-seed.py ../UniXNU "$WORK_DIR/runtime/data.dbr" "$WORK_DIR/runtime/inputs.json"
"""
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


def patch_tree(mount):
    # 1. Time zone -> Asia/Shanghai (UTC+8)
    replace_symlink(mount / 'private/etc/localtime', '/var/db/timezone/localtime')
    replace_symlink(mount / 'private/var/db/timezone/localtime', ZONEINFO_PATH)

    # 2. System-wide (login window) accessibility keyboard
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

    # 5. User-level prefs for the unixnu account
    home = mount / 'Users' / LAB_USER
    if home.is_dir():
        prefs = home / 'Library/Preferences'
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
    else:
        log(f'warning: Users/{LAB_USER} is not in the seed; skipped user prefs')


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    core = Path(sys.argv[1]).resolve()
    seed = Path(sys.argv[2]).resolve()
    inputs = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else seed.parent / 'inputs.json'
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
            patch_tree(mount)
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

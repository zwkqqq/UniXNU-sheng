#!/usr/bin/env python3
"""Patch the UniXNU core checkout with the sheng four-option boot-menu actions.

Adds three `type = "action"` values to UniXNULib so the boot menu can offer:
  * hyperos   - switch Qualcomm ABL active slot to A and cold-reboot into HyperOS
  * recovery  - write misc BCB "boot-recovery" + SDAM recovery reason
  * fastboot  - write misc BCB "bootonce-bootloader" + SDAM bootloader reason

The BCB / SDAM / GPT slot primitives are ported verbatim from
zus12873/SharkyWoA-UEFI-sheng (hardware-verified on Xiaomi Pad 6S Pro).

Usage:
    python3 scripts/patch-unixnu-bootmenu.py ../UniXNU
"""
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
CORE = Path(sys.argv[1]).resolve()
LIB = CORE / "package/UniXNUPkg/Library/UniXNULib"


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new.strip() in text:
        return
    if old not in text:
        raise SystemExit(f"patch-unixnu-bootmenu: anchor not found in {path}: {old[:120]!r}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print(f"patched {path.name}")


def main() -> None:
    if not LIB.is_dir():
        raise SystemExit(f"patch-unixnu-bootmenu: missing {LIB}")

    # 1. Copy the portable primitives + EFI glue into UniXNULib.
    for name in ("ShengBootResetCore.h", "SharkySlotCore.h", "ShengBootActions.c"):
        src = HERE / "bootmenu" / name
        dst = LIB / name
        if not src.is_file():
            raise SystemExit(f"patch-unixnu-bootmenu: missing {src}")
        shutil.copyfile(src, dst)
        print(f"installed {dst.name}")

    # 2. Extend UNIXNU_ACTION.
    replace_once(
        LIB / "Internal.h",
        "  UniXNUActionExit,\n  UniXNUActionTools\n} UNIXNU_ACTION;",
        "  UniXNUActionExit,\n  UniXNUActionTools,\n"
        "  UniXNUActionHyperos,\n  UniXNUActionRecovery,\n  UniXNUActionFastboot\n} UNIXNU_ACTION;",
    )

    # 2b. Declare the sheng action dispatcher for Boot.c.
    replace_once(
        LIB / "Internal.h",
        "UniXNUBootEntry (\n",
        "UniXNURunShengAction (\n  IN UNIXNU_ACTION  Action\n  );\n\n"
        "EFI_STATUS\nUniXNUBootEntry (\n",
    )

    # 3. Parse the new action strings from unixnu.toml.
    replace_once(
        LIB / "Config.c",
        '    } else if (AsciiStrCmp (Action, "tools") == 0) {\n      Entry->Action = UniXNUActionTools;\n    } else {',
        '    } else if (AsciiStrCmp (Action, "tools") == 0) {\n      Entry->Action = UniXNUActionTools;\n'
        '    } else if (AsciiStrCmp (Action, "hyperos") == 0) {\n      Entry->Action = UniXNUActionHyperos;\n'
        '    } else if (AsciiStrCmp (Action, "recovery") == 0) {\n      Entry->Action = UniXNUActionRecovery;\n'
        '    } else if (AsciiStrCmp (Action, "fastboot") == 0) {\n      Entry->Action = UniXNUActionFastboot;\n'
        '    } else {',
    )

    # 4. Dispatch the new actions in RunAction().
    replace_once(
        LIB / "Boot.c",
        '    case UniXNUActionExit:\n      UniXNULog ("action: exit");\n      return EFI_SUCCESS;\n    default:',
        '    case UniXNUActionExit:\n      UniXNULog ("action: exit");\n      return EFI_SUCCESS;\n'
        '    case UniXNUActionHyperos:\n    case UniXNUActionRecovery:\n    case UniXNUActionFastboot:\n'
        '      return UniXNURunShengAction (Entry->Action);\n    default:',
    )

    # 5. Register the new source file and required protocol in the library INF.
    replace_once(
        LIB / "UniXNULib.inf",
        "  Boot.c\n  Config.c\n",
        "  Boot.c\n  Config.c\n  ShengBootActions.c\n",
    )
    replace_once(
        LIB / "UniXNULib.inf",
        "  gEfiBlockIoProtocolGuid           ## SOMETIMES_CONSUMES ## SOMETIMES_PRODUCES\n",
        "  gEfiBlockIoProtocolGuid           ## SOMETIMES_CONSUMES ## SOMETIMES_PRODUCES\n"
        "  gEfiUfsDeviceConfigProtocolGuid   ## SOMETIMES_CONSUMES\n",
    )

    # 6. Generate the five-option boot menu in unixnu.toml (core payload builder):
    #    1. HyperOS (default, no confirmation so the countdown can boot it)
    #    2. macOS
    #    3. Initialize macOS Data and boot
    #    4. Recovery
    #    5. Fastboot
    payload_py = CORE / "scripts/unixnu/payload.py"
    if not payload_py.is_file():
        raise SystemExit(f"patch-unixnu-bootmenu: missing {payload_py}")
    replace_once(
        payload_py,
        'timeout = {spec.get("timeout", 3)}',
        "timeout = 8",
    )
    replace_once(
        payload_py,
        'default = "xnu"',
        'default = "hyperos"',
    )
    replace_once(
        payload_py,
        """        f'[[entry]]\\nid = "xnu"\\ntitle = "{spec.get("title", "UniXNU")}"\\ntype = "xnu"\\npath = "Payloads/kernel.macho"\\n{initrd}'""",
        """        f'[[entry]]\\nid = "xnu"\\ntitle = "2. macOS ({spec.get("title", "UniXNU")})"\\ntype = "xnu"\\npath = "Payloads/kernel.macho"\\n{initrd}'""",
    )
    replace_once(
        payload_py,
        """        config += (f'[[entry]]\\nid = "install"\\ntitle = {json.dumps(install.get("title", "Install and boot"))}\\n'""",
        """        config += (f'[[entry]]\\nid = "install"\\ntitle = "3. Initialize macOS Data and boot"\\n'""",
    )
    replace_once(
        payload_py,
        """    # A loaded configuration replaces the built-in menu (UniXNULib Config.c) and with it that menu's Restart and Power off.
    config += ('[[entry]]\\nid = "reset"\\ntitle = "Restart"\\ntype = "action"\\naction = "reset"\\n'
               '[[entry]]\\nid = "shutdown"\\ntitle = "Power off"\\ntype = "action"\\naction = "shutdown"\\n')
    if spec.get('tools'):
        config += ('[[entry]]\\nid = "tools"\\ntitle = "Tools"\\ntype = "action"\\naction = "tools"\\n')
""",
        """    # Sheng five-option boot menu: HyperOS (default) / macOS / Initialize macOS Data / Recovery / Fastboot.
    config += ('[[entry]]\\nid = "hyperos"\\ntitle = "1. HyperOS (switch to A slot)"\\n'
               'type = "action"\\naction = "hyperos"\\n'
               '[[entry]]\\nid = "recovery"\\ntitle = "4. Recovery"\\ntype = "action"\\naction = "recovery"\\n'
               '[[entry]]\\nid = "fastboot"\\ntitle = "5. Fastboot"\\ntype = "action"\\naction = "fastboot"\\n')
""",
    )
    replace_once(
        payload_py,
        "    (stage / 'EFI/UniXNU/unixnu.toml').write_text(config)\n",
        """    # Reorder the entries so HyperOS is the first item the menu shows.
    _blocks = config.split('[[entry]]')
    _picked = []
    for _eid in ('hyperos', 'xnu', 'install', 'recovery', 'fastboot'):
        for _i, _block in enumerate(_blocks[1:]):
            if f'id = "{_eid}"' in _block:
                _picked.append('[[entry]]' + _block)
                del _blocks[_i + 1]
                break
    config = _blocks[0] + ''.join(_picked)
    (stage / 'EFI/UniXNU/unixnu.toml').write_text(config)
""",
    )
    print("patch-unixnu-bootmenu: OK")


if __name__ == "__main__":
    main()

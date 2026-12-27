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
    print("patch-unixnu-bootmenu: OK")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Add a UFS BlockIo stack to the UniXNU sheng firmware.

The stock UniXNU sheng firmware ships no UFS driver: the menu runs with only the
ramdisk / USB block devices, so the "HyperOS (switch to A slot)" action cannot
reach the GPTs to flip the Qualcomm ABL active slot nor write the UFS
bBootLunEn attribute, and the device just reboots into the same slot again.

This patch wires in:
  * ShengUfsHcDxe            - SM8550 UFSHCI protocol on top of ABL's live link
  * UfsPassThruDxe           - UFS pass-thru + EFI_UFS_DEVICE_CONFIG_PROTOCOL
  * ScsiBusDxe / ScsiDiskDxe - SCSI IO + BlockIo + BlockIo2 on every UFS LUN

Usage:
    python3 scripts/patch-uefi-ufs.py [device-repo] [uefi-sheng-repo]
"""
from pathlib import Path
import shutil
import sys

MODULES = (
    "shengPkg/Drivers/ShengUfsHcDxe/ShengUfsHcDxe.inf",
    "MdeModulePkg/Bus/Ufs/UfsPassThruDxe/UfsPassThruDxe.inf",
    "MdeModulePkg/Bus/Scsi/ScsiBusDxe/ScsiBusDxe.inf",
    "MdeModulePkg/Bus/Scsi/ScsiDiskDxe/ScsiDiskDxe.inf",
)


def insert_after(path: Path, anchor: str, lines: tuple[str, ...]) -> None:
    text = path.read_text(encoding="utf-8")
    marker = lines[0]
    if marker in text:
        print(f"already patched {path}")
        return
    if anchor not in text:
        raise SystemExit(f"patch-uefi-ufs: anchor not found in {path}: {anchor!r}")
    addition = "".join(f"  {line}\n" for line in lines)
    path.write_text(text.replace(anchor, anchor + addition, 1), encoding="utf-8")
    print(f"patched {path}")


def main() -> None:
    device = Path(sys.argv[1] if len(sys.argv) > 1 else "device").resolve()
    uefi = Path(sys.argv[2] if len(sys.argv) > 2 else "uefi-sheng").resolve()

    src = device / "drivers" / "ShengUfsHcDxe"
    dst = uefi / "Platforms" / "Xiaomi" / "shengPkg" / "Drivers" / "ShengUfsHcDxe"
    if not src.is_dir():
        raise SystemExit(f"patch-uefi-ufs: missing {src}")
    if not uefi.is_dir():
        raise SystemExit(f"patch-uefi-ufs: missing {uefi}")
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("ShengUfsHcDxe.c", "ShengUfsHcDxe.inf"):
        shutil.copyfile(src / name, dst / name)
    print(f"installed {dst}")

    # Components to build.
    dsc = uefi / "Silicon" / "Silicium" / "SiliciumPkg" / "SiliciumPkg.dsc.inc"
    insert_after(
        dsc,
        "  MdeModulePkg/Bus/Sd/SdDxe/SdDxe.inf\n",
        MODULES,
    )

    # Files to pack into the FV (DXE.inc is included by Platforms/Xiaomi/shengPkg/sheng.fdf).
    dxe = uefi / "Platforms" / "Xiaomi" / "shengPkg" / "Include" / "DXE.inc"
    insert_after(
        dxe,
        "  INF MdeModulePkg/Universal/Disk/UnicodeCollation/EnglishDxe/EnglishDxe.inf\n",
        tuple(f"INF {line}" for line in MODULES),
    )
    print("patch-uefi-ufs: OK")


if __name__ == "__main__":
    main()

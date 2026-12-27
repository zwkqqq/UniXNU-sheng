/** @file
  Sheng boot-menu actions: switch to HyperOS (A slot), Recovery and Fastboot.

  Ported from zus12873/SharkyWoA-UEFI-sheng (Include/ShengAutoBoot.c +
  Include/BootResetCore.h + Include/SharkySlotCore.h), whose BCB/SDAM/GPT
  primitives were hardware-verified on Xiaomi Pad 6S Pro (SM8550, sheng).

  Copyright (c) 2026, UniXNU contributors. All rights reserved.
  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#include "Internal.h"

#include <Protocol/BlockIo.h>
#include <Protocol/UfsDeviceConfig.h>

#define SHARKY_UEFI_TYPES
#include "SharkySlotCore.h"
#include "ShengBootResetCore.h"

STATIC UINT64 __attribute__((noinline))
ShengSmcCall4 (
  IN  UINT64  Fid,
  IN  UINT64  Arg1,
  IN  UINT64  Arg2,
  IN  UINT64  Arg3,
  OUT UINT64 *OutR1 OPTIONAL
  )
{
  register UINT64 X0 __asm__("x0") = Fid;
  register UINT64 X1 __asm__("x1") = Arg1;
  register UINT64 X2 __asm__("x2") = Arg2;
  register UINT64 X3 __asm__("x3") = Arg3;
  register UINT64 X4 __asm__("x4") = 0;
  register UINT64 X5 __asm__("x5") = 0;
  register UINT64 X6 __asm__("x6") = 0;
  register UINT64 X7 __asm__("x7") = 0;
  __asm__ volatile (
    "dsb sy\n\tsmc #0"
    : "+r"(X0), "+r"(X1), "+r"(X2), "+r"(X3), "+r"(X4), "+r"(X5), "+r"(X6), "+r"(X7)
    :
    : "x8", "x9", "x10", "x11", "x12", "x13", "x14", "x15", "x16", "x17", "memory"
    );
  if (OutR1 != NULL) {
    *OutR1 = X1;
  }
  return X0;
}

/* Disable Qualcomm SDI and clear TCSR_BOOT_MISC_DETECT download cookie so a
 * cold PSCI SYSTEM_RESET does not trap in SDI/ramdump. */
STATIC VOID
ShengClearDloadAndSdi (
  VOID
  )
{
  UINT64 R1_64 = 0, R1_32 = 0, R1 = 0;
  UINT64 R0_64 = ShengSmcCall4 (0xC2000601ULL, 1ULL, 0x02000601ULL, 0ULL, &R1_64);
  UINT64 R0_32 = ShengSmcCall4 (0x82000601ULL, 1ULL, 0x02000601ULL, 0ULL, &R1_32);
  UINT64 ScmBase;
  if (R0_64 == 0ULL && R1_64 == 1ULL) {
    ScmBase = 0xC2000000ULL;
  } else if (R0_32 == 0ULL && R1_32 == 1ULL) {
    ScmBase = 0x82000000ULL;
  } else {
    ScmBase = 0xC2000000ULL;
  }

  (VOID)ShengSmcCall4 (ScmBase | 0x0109ULL, 2ULL, 1ULL, 0ULL, &R1);
  (VOID)ShengSmcCall4 (ScmBase | 0x0502ULL, 2ULL, 0x01FD9000ULL, 0ULL, &R1);
  (VOID)ShengSmcCall4 (ScmBase | 0x0110ULL, 2ULL, 0x10ULL, 0ULL, &R1);
}

/* Write standard Android BCB to LUN 0 misc partition (LBA 1024, 4096 B blocks). */
STATIC EFI_STATUS
ShengWriteMiscBcb (
  IN CONST CHAR8 *Command
  )
{
  EFI_STATUS  Status;
  UINTN       HandleCount = 0;
  EFI_HANDLE *Handles = NULL;

  Status = gBS->LocateHandleBuffer (ByProtocol, &gEfiBlockIoProtocolGuid, NULL, &HandleCount, &Handles);
  if (EFI_ERROR (Status) || Handles == NULL) {
    return Status;
  }

  EFI_STATUS WriteStatus = EFI_NOT_FOUND;
  for (UINTN I = 0; I < HandleCount; I++) {
    EFI_BLOCK_IO_PROTOCOL *BlkIo = NULL;
    if (EFI_ERROR (gBS->HandleProtocol (Handles[I], &gEfiBlockIoProtocolGuid, (VOID **)&BlkIo)) ||
        BlkIo == NULL || BlkIo->Media == NULL || !BlkIo->Media->MediaPresent) {
      continue;
    }
    if (!BlkIo->Media->LogicalPartition &&
        BlkIo->Media->BlockSize == 4096 &&
        BlkIo->Media->LastBlock > 10000000ULL) {
      UINT8 *Buf = AllocateZeroPool (4096);
      if (Buf != NULL) {
        UINTN CmdLen = AsciiStrLen (Command);
        if (CmdLen > 31) {
          CmdLen = 31;
        }
        CopyMem (Buf, Command, CmdLen);
        WriteStatus = BlkIo->WriteBlocks (BlkIo, BlkIo->Media->MediaId, 1024ULL, 4096, Buf);
        if (!EFI_ERROR (WriteStatus)) {
          BlkIo->FlushBlocks (BlkIo);
        }
        FreePool (Buf);
      }
      break;
    }
  }
  FreePool (Handles);
  return WriteStatus;
}

STATIC VOID
ShengSetPmicRebootReason (
  IN UINT8 Reason
  )
{
  struct br_arbiter Arbiter = {
    (volatile UINT32 *)(UINTN)0x0C400000ULL,
    (volatile UINT32 *)(UINTN)0x0C42D000ULL,
    0
  };
  struct br_found Found;
  if (br_find (&Arbiter, &Found) == 0 && Found.owner == (int)Arbiter.ee) {
    UINT8 Before = 0, After = 0;
    (VOID)br_set_reboot_reason (
            (volatile UINT32 *)(UINTN)0x0C440000ULL,
            (volatile UINT32 *)(UINTN)0x0C500000ULL,
            &Arbiter, Found.apid, Reason, &Before, &After
            );
    UniXNULog ("bootmenu: SDAM0 0x71:0x48 reason=%u apid=%d (%u->%u)",
               (UINT32)Reason, Found.apid, (UINT32)Before, (UINT32)After);
  } else {
    UniXNULog ("bootmenu: SDAM0 arbiter not found; relying on misc BCB");
  }
}

/* One-shot "boot HyperOS once" request in PMK8550 SDAM0 (PPID 0x071) byte 0x49:
 * the same piano bootflag contract the pre-UEFI Stage 0 selector and Android use.
 * 0x00 is the factory baseline (default = UEFI menu), 0xA0|bits is ours with
 * bit0 ONCE_ANDROID; the selector consumes it back to 0x00 before jumping to
 * the stock HyperOS kernel in the same slot, so the next cold boot returns to
 * the menu without touching any GPT or UFS attribute. */
#define SHENG_SDAM_FLAG_CELL  0x49U
#define SHENG_FLAG_ONCE_ANDROID 0xA1U

STATIC BOOLEAN
ShengRequestOneShotHyperos (
  VOID
  )
{
  struct br_arbiter Arbiter = {
    (volatile UINT32 *)(UINTN)0x0C400000ULL,
    (volatile UINT32 *)(UINTN)0x0C42D000ULL,
    0
  };
  struct br_found Found;
  UINT8 Old = 0, After = 0;

  if (br_find (&Arbiter, &Found) != 0 || Found.owner != (int)Arbiter.ee) {
    UniXNULog ("bootmenu: SDAM0 arbiter not found; cannot write bootflag");
    return FALSE;
  }
  if (br_read8 ((volatile UINT32 *)(UINTN)0x0C440000ULL, &Arbiter, Found.apid,
                SHENG_SDAM_FLAG_CELL, &Old) != 0) {
    UniXNULog ("bootmenu: SDAM0 0x71:0x49 read failed");
    return FALSE;
  }
  /* Refuse to overwrite a byte that is neither the 0x00 baseline nor ours. */
  if (Old != 0x00 && ((Old & 0xF8U) != 0xA0U || (Old & 0x03U) == 0x03U)) {
    UniXNULog ("bootmenu: SDAM0 flag 0x%02x is foreign; not writing", (UINT32)Old);
    return FALSE;
  }
  if (br_write8 ((volatile UINT32 *)(UINTN)0x0C500000ULL, Found.apid,
                 SHENG_SDAM_FLAG_CELL, (UINT8)SHENG_FLAG_ONCE_ANDROID) != 0) {
    UniXNULog ("bootmenu: SDAM0 0x71:0x49 write failed");
    return FALSE;
  }
  if (br_read8 ((volatile UINT32 *)(UINTN)0x0C440000ULL, &Arbiter, Found.apid,
                SHENG_SDAM_FLAG_CELL, &After) != 0 || After != (UINT8)SHENG_FLAG_ONCE_ANDROID) {
    UniXNULog ("bootmenu: SDAM0 0x71:0x49 verify failed (%u->%u)",
               (UINT32)Old, (UINT32)After);
    return FALSE;
  }
  UniXNULog ("bootmenu: SDAM0 0x71:0x49 %u -> %u (once Android)", (UINT32)Old, (UINT32)After);
  return TRUE;
}

STATIC EFI_STATUS
ShengSetUfsBootLun (
  IN SHARKY_SLOT TargetSlot
  )
{
  EFI_STATUS  Status;
  UINTN       HandleCount = 0;
  EFI_HANDLE *Handles = NULL;
  UINT32      TargetVal = (TargetSlot == SharkySlotA) ? 1U : 2U;

  Status = gBS->LocateHandleBuffer (ByProtocol, &gEfiUfsDeviceConfigProtocolGuid, NULL, &HandleCount, &Handles);
  if (EFI_ERROR (Status) || Handles == NULL || HandleCount == 0) {
    return EFI_NOT_FOUND;
  }

  EFI_STATUS Result = EFI_NOT_FOUND;
  for (UINTN I = 0; I < HandleCount; I++) {
    EFI_UFS_DEVICE_CONFIG_PROTOCOL *UfsCfg = NULL;
    if (EFI_ERROR (gBS->HandleProtocol (Handles[I], &gEfiUfsDeviceConfigProtocolGuid, (VOID **)&UfsCfg)) ||
        UfsCfg == NULL || UfsCfg->RwUfsAttribute == NULL) {
      continue;
    }
    UINT32 CurVal = 0U;
    UINT32 Sz = sizeof (UINT32);
    EFI_STATUS RdSt = UfsCfg->RwUfsAttribute (UfsCfg, TRUE, 0x00, 0, 0, (UINT8 *)&CurVal, &Sz);
    UINT32 WrVal = TargetVal;
    Sz = sizeof (UINT32);
    EFI_STATUS WrSt = UfsCfg->RwUfsAttribute (UfsCfg, FALSE, 0x00, 0, 0, (UINT8 *)&WrVal, &Sz);
    UINT32 VerifyVal = 0U;
    Sz = sizeof (UINT32);
    EFI_STATUS VfSt = UfsCfg->RwUfsAttribute (UfsCfg, TRUE, 0x00, 0, 0, (UINT8 *)&VerifyVal, &Sz);
    UniXNULog ("bootmenu: UFS bBootLunEn %u(%r) -> %u(%r) verify=%u(%r)",
               CurVal, RdSt, TargetVal, WrSt, VerifyVal, VfSt);
    Result = (!EFI_ERROR (WrSt) && (!EFI_ERROR (VfSt) ? (VerifyVal == TargetVal) : TRUE))
               ? EFI_SUCCESS : (EFI_ERROR (WrSt) ? WrSt : EFI_DEVICE_ERROR);
    break;
  }
  FreePool (Handles);
  return Result;
}

/* Flip the Qualcomm ABL active A/B slot on every raw 4K UFS LUN, plus hardware
 * bBootLunEn. Uses the exact GPT attribute + inactive-type-GUID rules verified
 * in SharkySlotCore.h. */
STATIC VOID
ShengSwitchActiveSlotAllLuns (
  IN SHARKY_SLOT TargetSlot
  )
{
  UINTN       HandleCount = 0;
  EFI_HANDLE *Handles = NULL;

  if (EFI_ERROR (gBS->LocateHandleBuffer (ByProtocol, &gEfiBlockIoProtocolGuid, NULL, &HandleCount, &Handles)) ||
      Handles == NULL || HandleCount == 0) {
    return;
  }

  UINTN  EntriesBufSz = (UINTN)SHARKY_GPT_MAX_ENTRIES * (UINTN)SHARKY_GPT_ENTRY_SIZE;
  UINT8 *PrimHdr = AllocateZeroPool (SHARKY_GPT_SECTOR_SIZE);
  UINT8 *BakHdr  = AllocateZeroPool (SHARKY_GPT_SECTOR_SIZE);
  UINT8 *Entries = AllocateZeroPool (EntriesBufSz);
  if (PrimHdr != NULL && BakHdr != NULL && Entries != NULL) {
    for (UINTN I = 0; I < HandleCount; I++) {
      EFI_BLOCK_IO_PROTOCOL *BlkIo = NULL;
      if (EFI_ERROR (gBS->HandleProtocol (Handles[I], &gEfiBlockIoProtocolGuid, (VOID **)&BlkIo)) ||
          BlkIo == NULL || BlkIo->Media == NULL || !BlkIo->Media->MediaPresent ||
          BlkIo->Media->LogicalPartition || BlkIo->Media->BlockSize != SHARKY_GPT_SECTOR_SIZE ||
          BlkIo->Media->LastBlock < 32ULL) {
        continue;
      }
      if (EFI_ERROR (BlkIo->ReadBlocks (BlkIo, BlkIo->Media->MediaId, 1ULL, SHARKY_GPT_SECTOR_SIZE, PrimHdr))) {
        continue;
      }
      UINT32 Hsz = 0, Npe = 0;
      UINT64 AltLba = 0, Pelba = 0;
      if (!SharkyValidateGptPrimary (PrimHdr, NULL, &Hsz, &Npe, &AltLba, &Pelba)) {
        continue;
      }
      UINT64 EntryBlocks = (((UINT64)Npe * SHARKY_GPT_ENTRY_SIZE) + (SHARKY_GPT_SECTOR_SIZE - 1ULL)) / SHARKY_GPT_SECTOR_SIZE;
      UINTN  EntryBytes  = (UINTN)(EntryBlocks * SHARKY_GPT_SECTOR_SIZE);
      if (Pelba < 2ULL || Pelba + EntryBlocks > BlkIo->Media->LastBlock || EntryBytes > EntriesBufSz) {
        continue;
      }
      if (EFI_ERROR (BlkIo->ReadBlocks (BlkIo, BlkIo->Media->MediaId, Pelba, EntryBytes, Entries))) {
        continue;
      }
      if (!SharkyValidateGptPrimary (PrimHdr, Entries, &Hsz, &Npe, &AltLba, &Pelba)) {
        continue;
      }

      BOOLEAN BakValid = FALSE;
      UINT64  BakPelba = 0ULL;
      if (AltLba > Pelba + EntryBlocks && AltLba <= BlkIo->Media->LastBlock &&
          !EFI_ERROR (BlkIo->ReadBlocks (BlkIo, BlkIo->Media->MediaId, AltLba, SHARKY_GPT_SECTOR_SIZE, BakHdr))) {
        if (SharkyValidateGptBackup (BakHdr, AltLba, Pelba, EntryBlocks, Npe, &BakPelba)) {
          BakValid = TRUE;
        }
      }

      UINT32 Modified = SharkySwitchGptLunSlotInPlace (
                          PrimHdr, Entries, Npe, BakValid ? BakHdr : NULL, TargetSlot
                          );
      if (Modified == 0U) {
        continue;
      }
      UniXNULog ("bootmenu: GPT slot switch modified %u field(s) on UFS LUN", (UINT32)Modified);

      (VOID)BlkIo->WriteBlocks (BlkIo, BlkIo->Media->MediaId, Pelba, EntryBytes, Entries);
      (VOID)BlkIo->WriteBlocks (BlkIo, BlkIo->Media->MediaId, 1ULL, SHARKY_GPT_SECTOR_SIZE, PrimHdr);
      if (BakValid) {
        (VOID)BlkIo->WriteBlocks (BlkIo, BlkIo->Media->MediaId, BakPelba, EntryBytes, Entries);
        (VOID)BlkIo->WriteBlocks (BlkIo, BlkIo->Media->MediaId, AltLba, SHARKY_GPT_SECTOR_SIZE, BakHdr);
      }
      BlkIo->FlushBlocks (BlkIo);
    }
    (VOID)ShengSetUfsBootLun (TargetSlot);
  }
  if (PrimHdr != NULL) { FreePool (PrimHdr); }
  if (BakHdr  != NULL) { FreePool (BakHdr); }
  if (Entries != NULL) { FreePool (Entries); }
  FreePool (Handles);
}

STATIC VOID
ShengColdReboot (
  VOID
  )
{
  (VOID)ShengSmcCall4 (0x84000009ULL, 0, 0, 0, NULL); /* PSCI 0.2 SYSTEM_RESET */
  gRT->ResetSystem (EfiResetCold, EFI_SUCCESS, 0, NULL);
}

EFI_STATUS
UniXNURunShengAction (
  IN UNIXNU_ACTION Action
  )
{
  switch (Action) {
    case UniXNUActionHyperos:
      UniXNULog ("action: one-shot HyperOS (SDAM flag + cold reset)");
      if (!ShengRequestOneShotHyperos ()) {
        UniXNULog ("action: bootflag write failed; trying slot switch");
        ShengSwitchActiveSlotAllLuns (SharkySlotA);
      }
      ShengSetPmicRebootReason (BR_REBOOT_NORMAL);
      ShengClearDloadAndSdi ();
      ShengColdReboot ();
      return EFI_SUCCESS;

    case UniXNUActionRecovery:
      UniXNULog ("action: reboot to Recovery");
      (VOID)ShengWriteMiscBcb ("boot-recovery");
      ShengSetPmicRebootReason (BR_REBOOT_RECOVERY);
      ShengClearDloadAndSdi ();
      ShengColdReboot ();
      return EFI_SUCCESS;

    case UniXNUActionFastboot:
      UniXNULog ("action: reboot to Fastboot");
      (VOID)ShengWriteMiscBcb ("bootonce-bootloader");
      ShengSetPmicRebootReason (BR_REBOOT_BOOTLOADER);
      ShengClearDloadAndSdi ();
      ShengColdReboot ();
      return EFI_SUCCESS;

    default:
      return EFI_UNSUPPORTED;
  }
}

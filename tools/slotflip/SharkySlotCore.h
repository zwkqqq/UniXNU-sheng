// SPDX-License-Identifier: MIT
// SharkySlotCore.h — Portable Android Boot Image v4 classifier and Qualcomm ABL
// GPT A/B active-slot switcher for WinSheng (Xiaomi Pad 6S Pro / SM8550).
//
// Zero OS / EDK2 dependencies so both UEFI (ShengAutoBoot.c) and ASan/UBSan
// host unit tests execute the EXACT same C logic and IEEE CRC32 math.
#ifndef SHARKY_SLOT_CORE_H
#define SHARKY_SLOT_CORE_H

#ifndef SHARKY_TYPES_DEFINED
#define SHARKY_TYPES_DEFINED
#if defined(SHARKY_UEFI_TYPES)
typedef UINT8   sharky_u8;
typedef UINT16  sharky_u16;
typedef UINT32  sharky_u32;
typedef UINT64  sharky_u64;
typedef INT32   sharky_i32;
typedef INT64   sharky_i64;
typedef UINTN   sharky_usize;
#else
#include <stdint.h>
#include <stddef.h>
typedef uint8_t  sharky_u8;
typedef uint16_t sharky_u16;
typedef uint32_t sharky_u32;
typedef uint64_t sharky_u64;
typedef int32_t  sharky_i32;
typedef int64_t  sharky_i64;
typedef size_t   sharky_usize;
#endif
#endif

/* Qualcomm ABL GPT Partition Attributes (bits 48..55):
 *   bits 48..49: priority        (0..3)
 *   bit  50:     active          (0/1)
 *   bits 51..53: tries_remaining (0..7)
 *   bit  54:     successful      (0/1)
 *   bit  55:     unbootable      (0/1)
 */
#define SHARKY_GPT_ATTR_AB_MASK      0x00FF000000000000ULL
#define SHARKY_GPT_ATTR_ACTIVE_BIT   0x0004000000000000ULL
#define SHARKY_GPT_ATTR_TARGET_SLOT  0x007F000000000000ULL /* prio=3 | active=1 | tries=7 | ok=1 */
#define SHARKY_GPT_ATTR_OLD_SLOT     0x007A000000000000ULL /* prio=2 | active=0 | tries=7 | ok=1 */

/* Qualcomm inactive A/B slot PartitionTypeGUID (77036cd4-03d5-42bb-8ed1-37e5a88baa34).
 * XBL & ABL locate active firmware/boot partitions (aop/tz/hyp/abl/boot/vbmeta/...) by
 * PartitionTypeGUID, tagging the inactive slot's entries with this GUID. Switching slots
 * MUST swap PartitionTypeGUIDs between paired *_a / *_b entries AND update UFS bBootLunEn! */
static inline sharky_u32
SharkyGuidEquals (const sharky_u8 *A, const sharky_u8 *B)
{
  sharky_u32 Diff = 0u;
  for (sharky_u32 i = 0u; i < 16u; i++) {
    Diff |= (sharky_u32)(A[i] ^ B[i]);
  }
  return (Diff == 0u) ? 1u : 0u;
}

static inline sharky_u32
SharkyGuidIsInactiveSlot (const sharky_u8 *Guid16)
{
  static const sharky_u8 kInactiveGuid[16] = {
    0xd4u, 0x6cu, 0x03u, 0x77u, /* 77036cd4 LE */
    0xd5u, 0x03u,               /* 03d5 LE */
    0xbbu, 0x42u,               /* 42bb LE */
    0x8eu, 0xd1u,               /* 8ed1 BE */
    0x37u, 0xe5u, 0xa8u, 0x8bu, 0xaau, 0x34u
  };
  return SharkyGuidEquals (Guid16, kInactiveGuid);
}

static inline void
SharkySwapTypeGuid16 (sharky_u8 *EntryA, sharky_u8 *EntryB)
{
  for (sharky_u32 i = 0u; i < 16u; i++) {
    sharky_u8 Tmp = EntryA[i];
    EntryA[i] = EntryB[i];
    EntryB[i] = Tmp;
  }
}

#define SHARKY_GPT_SECTOR_SIZE       4096u
#define SHARKY_GPT_ENTRY_SIZE        128u
#define SHARKY_GPT_MAX_ENTRIES       256u
#define SHARKY_UEFI_MAX_KERNEL_SIZE  (8u * 1024u * 1024u)

/* Single-slot multi-OS cold-reset-proof mailbox (matches BootShim/BootShim.Dualboot.S & BootResetCore.h bit-for-bit):
 * Hardware-verified on Xiaomi Pad 6S Pro (SM8550, HyperOS 3 OS3.0.303.0):
 *   - Cold PSCI_SYSTEM_RESET wipes DRAM, and warm PSCI_SYSTEM_RESET2 hangs on sheng firmware.
 *   - PMK8550 SDAM2 (PPID=0x085, bytes 0x70..0x73, EE0 APSS-owned) survives cold PSCI_SYSTEM_RESET 100%!
 *   - Sharky Boot Menu writes 0x594B4853 ("SHKY") via SPMI v7 and issues clean cold PSCI_SYSTEM_RESET;
 *     BootShim.Dualboot.S reads 0x594B4853 via SPMI v7, clears it back to 0x00000000 (one-shot),
 *     and jumps directly to stock HyperOS _KernelStart with pristine x0..x3! */
#define SHARKY_DUALBOOT_SDAM_PPID    0x085u
#define SHARKY_DUALBOOT_SDAM_CELL    0x70u
#define SHARKY_DUALBOOT_SDAM_MAGIC   0x594B4853u /* "SHKY" LE */
#define SHARKY_DUALBOOT_SIG_OFF      0x40u       /* "EDK2-MSM" inside patched kernel header */
#define SHARKY_DUALBOOT_EXT_OFF      0x60u       /* "SHKYDB01" extended metadata marker */

typedef enum {
  SharkySlotNone = -1,
  SharkySlotA    = 0,
  SharkySlotB    = 1
} SHARKY_SLOT;

typedef enum {
  SharkyBootImgUnknown  = 0,
  SharkyBootImgUefi     = 1,
  SharkyBootImgHyperOs  = 2,
  SharkyBootImgDualboot = 3 /* Single-slot stock HyperOS + BootShim.Dualboot + UEFI FD */
} SHARKY_BOOTIMG_KIND;

typedef enum {
  SharkySwitchNoAction        = 0,
  SharkySwitchAlreadyHyperOs  = 1,
  SharkySwitchToSlotA         = 2,
  SharkySwitchToSlotB         = 3,
  SharkySwitchWarmDualboot    = 4 /* Single-slot warm-reboot into HyperOS in the SAME slot */
} SHARKY_SWITCH_DECISION;

typedef struct {
  sharky_u32 Valid;
  sharky_u64 StartLba;
  sharky_u64 EndLba;
  sharky_u64 Attributes;
} SHARKY_GPT_BOOT_INFO;

static inline sharky_u16
SharkyReadLe16 (const sharky_u8 *P)
{
  return (sharky_u16)P[0] | ((sharky_u16)P[1] << 8);
}

static inline sharky_u32
SharkyReadLe32 (const sharky_u8 *P)
{
  return (sharky_u32)P[0]
       | ((sharky_u32)P[1] << 8)
       | ((sharky_u32)P[2] << 16)
       | ((sharky_u32)P[3] << 24);
}

static inline sharky_u64
SharkyReadLe64 (const sharky_u8 *P)
{
  return (sharky_u64)SharkyReadLe32 (P)
       | ((sharky_u64)SharkyReadLe32 (P + 4) << 32);
}

static inline void
SharkyWriteLe32 (sharky_u8 *P, sharky_u32 V)
{
  P[0] = (sharky_u8)(V & 0xFFu);
  P[1] = (sharky_u8)((V >> 8) & 0xFFu);
  P[2] = (sharky_u8)((V >> 16) & 0xFFu);
  P[3] = (sharky_u8)((V >> 24) & 0xFFu);
}

static inline void
SharkyWriteLe64 (sharky_u8 *P, sharky_u64 V)
{
  SharkyWriteLe32 (P, (sharky_u32)(V & 0xFFFFFFFFu));
  SharkyWriteLe32 (P + 4, (sharky_u32)(V >> 32));
}

/* Standard IEEE 802.3 / UEFI GPT CRC32 (matches gBS->CalculateCrc32 bit-for-bit). */
static inline sharky_u32
SharkyCrc32 (const sharky_u8 *Data, sharky_usize Len)
{
  sharky_u32 Crc = 0xFFFFFFFFu;
  for (sharky_usize i = 0u; i < Len; i++) {
    Crc ^= (sharky_u32)Data[i];
    for (sharky_u32 b = 0u; b < 8u; b++) {
      sharky_u32 Mask = (sharky_u32)(-(sharky_i32)(Crc & 1u));
      Crc = (Crc >> 1) ^ (0xEDB88320u & Mask);
    }
  }
  return ~Crc;
}

static inline sharky_u32
SharkyGptEntryIsUsed (const sharky_u8 *Entry)
{
  sharky_u32 NonZero = 0u;
  for (sharky_u32 i = 0u; i < 16u; i++) {
    NonZero |= Entry[i];
  }
  return (NonZero != 0u) ? 1u : 0u;
}

/* Return SharkySlotA if UTF-16LE partition name ends with "_a",
 * SharkySlotB if it ends with "_b", or SharkySlotNone otherwise. */
static inline SHARKY_SLOT
SharkyGptEntrySlot (const sharky_u8 *Entry)
{
  if (!SharkyGptEntryIsUsed (Entry)) {
    return SharkySlotNone;
  }
  sharky_u32 Len = 0u;
  while (Len < 36u) {
    sharky_u16 Ch = SharkyReadLe16 (Entry + 56u + Len * 2u);
    if (Ch == 0u) {
      break;
    }
    Len++;
  }
  if (Len < 3u) {
    return SharkySlotNone;
  }
  sharky_u16 Penult = SharkyReadLe16 (Entry + 56u + (Len - 2u) * 2u);
  sharky_u16 Last   = SharkyReadLe16 (Entry + 56u + (Len - 1u) * 2u);
  if (Penult == (sharky_u16)'_') {
    if (Last == (sharky_u16)'a') {
      return SharkySlotA;
    }
    if (Last == (sharky_u16)'b') {
      return SharkySlotB;
    }
  }
  return SharkySlotNone;
}

static inline sharky_u32
SharkyGptEntryNameEqualsAscii (const sharky_u8 *Entry, const char *Ascii)
{
  if (!SharkyGptEntryIsUsed (Entry)) {
    return 0u;
  }
  sharky_u32 i = 0u;
  while (i < 36u && Ascii[i] != '\0') {
    sharky_u16 Ch = SharkyReadLe16 (Entry + 56u + i * 2u);
    if (Ch != (sharky_u16)(sharky_u8)Ascii[i]) {
      return 0u;
    }
    i++;
  }
  if (Ascii[i] != '\0') {
    return 0u;
  }
  if (i < 36u && SharkyReadLe16 (Entry + 56u + i * 2u) != 0u) {
    return 0u;
  }
  return 1u;
}

/* Validate a Primary GPT Header at LBA 1 and its Partition Entry Array CRC32. */
static inline sharky_u32
SharkyValidateGptPrimary (
  const sharky_u8 *PrimHdr,
  const sharky_u8 *Entries,
  sharky_u32      *OutHsz,
  sharky_u32      *OutNpe,
  sharky_u64      *OutAltLba,
  sharky_u64      *OutPelba
  )
{
  static const sharky_u8 Sig[8] = { 'E', 'F', 'I', ' ', 'P', 'A', 'R', 'T' };
  for (sharky_u32 i = 0u; i < 8u; i++) {
    if (PrimHdr[i] != Sig[i]) {
      return 0u;
    }
  }
  sharky_u32 Hsz   = SharkyReadLe32 (PrimHdr + 12u);
  sharky_u32 Hcrc  = SharkyReadLe32 (PrimHdr + 16u);
  sharky_u64 MyLba = SharkyReadLe64 (PrimHdr + 24u);
  sharky_u64 AltLba = SharkyReadLe64 (PrimHdr + 32u);
  sharky_u64 Pelba = SharkyReadLe64 (PrimHdr + 72u);
  sharky_u32 Npe   = SharkyReadLe32 (PrimHdr + 80u);
  sharky_u32 Pesz  = SharkyReadLe32 (PrimHdr + 84u);
  sharky_u32 Pecrc = SharkyReadLe32 (PrimHdr + 88u);

  if (Hsz < 92u || Hsz > 512u || Pesz != SHARKY_GPT_ENTRY_SIZE ||
      Npe == 0u || Npe > SHARKY_GPT_MAX_ENTRIES || MyLba != 1ULL || AltLba <= 1ULL) {
    return 0u;
  }

  /* Verify Primary Header CRC32 */
  sharky_u8 TmpHdr[512];
  for (sharky_u32 i = 0u; i < Hsz; i++) {
    TmpHdr[i] = PrimHdr[i];
  }
  SharkyWriteLe32 (TmpHdr + 16u, 0u);
  if (SharkyCrc32 (TmpHdr, Hsz) != Hcrc) {
    return 0u;
  }

  /* Verify Partition Entry Array CRC32 (if Entries buffer provided) */
  if (Entries != NULL) {
    if (SharkyCrc32 (Entries, (sharky_usize)Npe * SHARKY_GPT_ENTRY_SIZE) != Pecrc) {
      return 0u;
    }
  }

  if (OutHsz)    { *OutHsz    = Hsz; }
  if (OutNpe)    { *OutNpe    = Npe; }
  if (OutAltLba) { *OutAltLba = AltLba; }
  if (OutPelba)  { *OutPelba  = Pelba; }
  return 1u;
}

/* Validate a Backup GPT Header at AltLba matching the Primary GPT parameters. */
static inline sharky_u32
SharkyValidateGptBackup (
  const sharky_u8 *BakHdr,
  sharky_u64       ExpectedAltLba,
  sharky_u64       PrimPelba,
  sharky_u64       EntryBlocks,
  sharky_u32       ExpectedNpe,
  sharky_u64      *OutBakPelba
  )
{
  static const sharky_u8 Sig[8] = { 'E', 'F', 'I', ' ', 'P', 'A', 'R', 'T' };
  if (BakHdr == NULL) {
    return 0u;
  }
  for (sharky_u32 i = 0u; i < 8u; i++) {
    if (BakHdr[i] != Sig[i]) {
      return 0u;
    }
  }
  sharky_u32 Hsz      = SharkyReadLe32 (BakHdr + 12u);
  sharky_u32 Hcrc     = SharkyReadLe32 (BakHdr + 16u);
  sharky_u64 MyLba    = SharkyReadLe64 (BakHdr + 24u);
  sharky_u64 AltLba   = SharkyReadLe64 (BakHdr + 32u);
  sharky_u64 BakPelba = SharkyReadLe64 (BakHdr + 72u);
  sharky_u32 Npe      = SharkyReadLe32 (BakHdr + 80u);
  sharky_u32 Pesz     = SharkyReadLe32 (BakHdr + 84u);

  if (Hsz < 92u || Hsz > 512u || Pesz != SHARKY_GPT_ENTRY_SIZE ||
      Npe != ExpectedNpe || MyLba != ExpectedAltLba || AltLba != 1ULL) {
    return 0u;
  }
  if (BakPelba < PrimPelba + EntryBlocks || BakPelba + EntryBlocks > ExpectedAltLba) {
    return 0u;
  }

  sharky_u8 TmpHdr[512];
  for (sharky_u32 i = 0u; i < Hsz; i++) {
    TmpHdr[i] = BakHdr[i];
  }
  SharkyWriteLe32 (TmpHdr + 16u, 0u);
  if (SharkyCrc32 (TmpHdr, Hsz) != Hcrc) {
    return 0u;
  }

  if (OutBakPelba) {
    *OutBakPelba = BakPelba;
  }
  return 1u;
}

/* Inspect GPT entry array for boot_a and boot_b. Returns 1 if BOTH are present. */
static inline sharky_u32
SharkyFindBootAbEntries (
  const sharky_u8      *Entries,
  sharky_u32            Npe,
  SHARKY_GPT_BOOT_INFO *OutBootA,
  SHARKY_GPT_BOOT_INFO *OutBootB
  )
{
  OutBootA->Valid = 0u;
  OutBootB->Valid = 0u;
  for (sharky_u32 i = 0u; i < Npe; i++) {
    const sharky_u8 *E = Entries + (sharky_usize)i * SHARKY_GPT_ENTRY_SIZE;
    if (SharkyGptEntryNameEqualsAscii (E, "boot_a")) {
      OutBootA->Valid      = 1u;
      OutBootA->StartLba   = SharkyReadLe64 (E + 32u);
      OutBootA->EndLba     = SharkyReadLe64 (E + 40u);
      OutBootA->Attributes = SharkyReadLe64 (E + 48u);
    } else if (SharkyGptEntryNameEqualsAscii (E, "boot_b")) {
      OutBootB->Valid      = 1u;
      OutBootB->StartLba   = SharkyReadLe64 (E + 32u);
      OutBootB->EndLba     = SharkyReadLe64 (E + 40u);
      OutBootB->Attributes = SharkyReadLe64 (E + 48u);
    }
  }
  return (OutBootA->Valid && OutBootB->Valid) ? 1u : 0u;
}

/* Determine active A/B slot from boot_a and boot_b GPT attributes. */
static inline SHARKY_SLOT
SharkyDetectActiveSlot (sharky_u64 AttrA, sharky_u64 AttrB)
{
  sharky_u32 ActA = ((AttrA & SHARKY_GPT_ATTR_ACTIVE_BIT) != 0ULL) ? 1u : 0u;
  sharky_u32 ActB = ((AttrB & SHARKY_GPT_ATTR_ACTIVE_BIT) != 0ULL) ? 1u : 0u;
  if (ActA && !ActB) {
    return SharkySlotA;
  }
  if (ActB && !ActA) {
    return SharkySlotB;
  }
  sharky_u32 PrioA = (sharky_u32)((AttrA >> 48) & 3ULL);
  sharky_u32 PrioB = (sharky_u32)((AttrB >> 48) & 3ULL);
  return (PrioB > PrioA) ? SharkySlotB : SharkySlotA;
}

/* Check whether the first 4096 bytes of a boot partition's kernel payload (page 1)
 * carries the single-slot BootShim.Dualboot header ("ARM\x64" at +0x38 and "EDK2-MSM" at +0x40,
 * optionally preceded by Qualcomm's 20-byte "UNCOMPRESSED_IMG" wrapper). */
static inline sharky_u32
SharkyKernelPageIsDualboot (const sharky_u8 *KernelPage1)
{
  static const sharky_u8 Arm64Mag[4] = { 'A', 'R', 'M', 0x64u };
  static const sharky_u8 DbSig[8]    = { 'E', 'D', 'K', '2', '-', 'M', 'S', 'M' };
  static const sharky_u8 UncSig[16]  = {
    'U', 'N', 'C', 'O', 'M', 'P', 'R', 'E', 'S', 'S', 'E', 'D', '_', 'I', 'M', 'G'
  };
  if (KernelPage1 == NULL) {
    return 0u;
  }
  sharky_u32 Base = 0u;
  sharky_u32 IsUnc = 1u;
  for (sharky_u32 i = 0u; i < 16u; i++) {
    if (KernelPage1[i] != UncSig[i]) {
      IsUnc = 0u;
      break;
    }
  }
  if (IsUnc) {
    Base = 0x14u;
  }
  for (sharky_u32 i = 0u; i < 4u; i++) {
    if (KernelPage1[Base + 0x38u + i] != Arm64Mag[i]) {
      return 0u;
    }
  }
  for (sharky_u32 i = 0u; i < 8u; i++) {
    if (KernelPage1[Base + SHARKY_DUALBOOT_SIG_OFF + i] != DbSig[i]) {
      return 0u;
    }
  }
  return 1u;
}

/* Classify a boot_a/boot_b partition from its Android Boot Image header (page 0)
 * and optional kernel header page (page 1, 4096 bytes). */
static inline SHARKY_BOOTIMG_KIND
SharkyClassifyBootImage (const sharky_u8 *HdrPage0, const sharky_u8 *KernelPage1)
{
  static const sharky_u8 Magic[8] = { 'A', 'N', 'D', 'R', 'O', 'I', 'D', '!' };
  if (HdrPage0 == NULL) {
    return SharkyBootImgUnknown;
  }
  for (sharky_u32 i = 0u; i < 8u; i++) {
    if (HdrPage0[i] != Magic[i]) {
      return SharkyBootImgUnknown;
    }
  }
  sharky_u32 HeaderVer   = SharkyReadLe32 (HdrPage0 + 40u);
  sharky_u32 KernelSize  = SharkyReadLe32 (HdrPage0 + 8u);
  /* v0/v1/v2 store kernel_addr at +12 and ramdisk_size at +16; v3/v4 store ramdisk_size at +12. */
  sharky_u32 RamdiskSize = (HeaderVer <= 2u) ? SharkyReadLe32 (HdrPage0 + 16u) : SharkyReadLe32 (HdrPage0 + 12u);

  if (KernelSize > 0u && KernelPage1 != NULL && SharkyKernelPageIsDualboot (KernelPage1)) {
    return SharkyBootImgDualboot;
  }
  if (KernelSize > 0u && KernelSize < SHARKY_UEFI_MAX_KERNEL_SIZE && RamdiskSize == 0u) {
    return SharkyBootImgUefi;
  }
  if (KernelSize >= SHARKY_UEFI_MAX_KERNEL_SIZE || RamdiskSize > 0u) {
    return SharkyBootImgHyperOs;
  }
  return SharkyBootImgUnknown;
}

/* Backward-compatible wrapper when only page 0 is available. */
static inline SHARKY_BOOTIMG_KIND
SharkyClassifyBootHeader (const sharky_u8 *Hdr)
{
  return SharkyClassifyBootImage (Hdr, NULL);
}

/* Detect post-WinPE legacy dual-slot -> single-slot migration handoff:
 * When the active slot holds legacy standalone UEFI-sheng and the inactive slot
 * has just been patched in-place into Single-Slot Dualboot (preserving stock HyperOS
 * alongside its matching vendor_boot/init_boot/system slot), return the inactive slot
 * so UEFI performs a 1:1 Qualcomm SM8550 A/B slot switch (GPT TypeGUID/Attr + UFS bBootLunEn)
 * and reboots straight into the permanent Single-Slot Dualboot slot. */
static inline SHARKY_SLOT
SharkyShouldAutoMigrateToDualbootSlot (
  SHARKY_SLOT         ActiveSlot,
  SHARKY_BOOTIMG_KIND BootAKind,
  SHARKY_BOOTIMG_KIND BootBKind
  )
{
  SHARKY_BOOTIMG_KIND ActiveKind   = (ActiveSlot == SharkySlotA) ? BootAKind : BootBKind;
  SHARKY_BOOTIMG_KIND InactiveKind = (ActiveSlot == SharkySlotA) ? BootBKind : BootAKind;
  if (ActiveKind == SharkyBootImgUefi && InactiveKind == SharkyBootImgDualboot) {
    return (ActiveSlot == SharkySlotA) ? SharkySlotB : SharkySlotA;
  }
  return SharkySlotNone;
}

/* Decide how HyperOS should be booted:
 *   - Active slot is SharkyBootImgDualboot -> SharkySwitchWarmDualboot (single-slot warm reset, ZERO GPT/UFS writes!)
 *   - Active slot is SharkyBootImgHyperOs  -> SharkySwitchAlreadyHyperOs (e.g. fastboot boot UEFI-sheng.img)
 *   - Active slot is SharkyBootImgUefi + inactive is HyperOS -> legacy A/B slot switch fallback */
static inline SHARKY_SWITCH_DECISION
SharkyDecideHyperOsSlotSwitch (
  SHARKY_SLOT         ActiveSlot,
  SHARKY_BOOTIMG_KIND BootAKind,
  SHARKY_BOOTIMG_KIND BootBKind
  )
{
  SHARKY_BOOTIMG_KIND ActiveKind   = (ActiveSlot == SharkySlotA) ? BootAKind : BootBKind;
  SHARKY_BOOTIMG_KIND InactiveKind = (ActiveSlot == SharkySlotA) ? BootBKind : BootAKind;

  if (ActiveKind == SharkyBootImgDualboot) {
    return SharkySwitchWarmDualboot;
  }
  if (ActiveKind == SharkyBootImgHyperOs) {
    /* Already on stock HyperOS slot (e.g. booted via `fastboot boot UEFI-sheng.img`). */
    return SharkySwitchAlreadyHyperOs;
  }
  if (ActiveKind == SharkyBootImgUefi && InactiveKind == SharkyBootImgHyperOs) {
    return (ActiveSlot == SharkySlotA) ? SharkySwitchToSlotB : SharkySwitchToSlotA;
  }
  return SharkySwitchNoAction;
}

static inline sharky_u32
SharkyGptEntriesAreAbPair (const sharky_u8 *EntryA, const sharky_u8 *EntryB)
{
  if (SharkyGptEntrySlot (EntryA) != SharkySlotA ||
      SharkyGptEntrySlot (EntryB) != SharkySlotB) {
    return 0u;
  }
  sharky_u32 LenA = 0u, LenB = 0u;
  while (LenA < 36u && SharkyReadLe16 (EntryA + 56u + LenA * 2u) != 0u) {
    LenA++;
  }
  while (LenB < 36u && SharkyReadLe16 (EntryB + 56u + LenB * 2u) != 0u) {
    LenB++;
  }
  if (LenA != LenB || LenA < 3u) {
    return 0u;
  }
  for (sharky_u32 i = 0u; i + 2u < LenA; i++) {
    if (SharkyReadLe16 (EntryA + 56u + i * 2u) != SharkyReadLe16 (EntryB + 56u + i * 2u)) {
      return 0u;
    }
  }
  return 1u;
}

/* Apply 1:1 Qualcomm ABL / bootctrl A/B active slot switch in-place on a LUN's
 * Primary GPT Header, Partition Entry Array, and optional Backup GPT Header:
 *   1. For every paired <name>_a / <name>_b on the same LUN (LUN4 & LUN0),
 *      swap PartitionTypeGUID (bytes 0..15) onto TargetSlot if TargetSlot
 *      currently holds Qualcomm's inactive GUID (77036cd4-03d5-42bb-8ed1-37e5a88baa34)
 *      or if the non-target slot currently holds the ACTIVE_BIT (idempotent!).
 *   2. Update A/B GPT attributes (bits 55:48): TargetSlot -> 0x7F (prio=3,
 *      active=1, tries=7, ok=1); OldSlot -> 0x7A (prio=2, active=0, tries=7, ok=1),
 *      preserving bits 63:56 and bits 47:0.
 *   3. Recompute PartitionEntryArrayCRC32 and HeaderCRC32 on BOTH Primary & Backup.
 *
 * Returns the number of *_a / *_b GPT entries updated (0 = LUN had no A/B entries
 * and MUST NOT be written back).
 */
static inline sharky_u32
SharkySwitchGptLunSlotInPlace (
  sharky_u8  *PrimHdr,
  sharky_u8  *Entries,
  sharky_u32  Npe,
  sharky_u8  *BakHdr,      /* Optional: may be NULL if backup header unavailable */
  SHARKY_SLOT TargetSlot
  )
{
  if (PrimHdr == NULL || Entries == NULL || Npe == 0u || Npe > SHARKY_GPT_MAX_ENTRIES) {
    return 0u;
  }
  if (TargetSlot != SharkySlotA && TargetSlot != SharkySlotB) {
    return 0u;
  }

  sharky_u32 PrimHsz = SharkyReadLe32 (PrimHdr + 12u);
  if (PrimHsz < 92u || PrimHsz > 512u) {
    return 0u;
  }

  /* Pass 1: Swap PartitionTypeGUIDs between paired <base>_a and <base>_b on this LUN
   * (1:1 Qualcomm bootctrl/gpt-utils parity — MUST happen BEFORE overwriting ACTIVE_BIT!). */
  for (sharky_u32 i = 0u; i < Npe; i++) {
    sharky_u8 *EA = Entries + (sharky_usize)i * SHARKY_GPT_ENTRY_SIZE;
    if (SharkyGptEntrySlot (EA) != SharkySlotA) {
      continue;
    }
    for (sharky_u32 j = 0u; j < Npe; j++) {
      sharky_u8 *EB = Entries + (sharky_usize)j * SHARKY_GPT_ENTRY_SIZE;
      if (!SharkyGptEntriesAreAbPair (EA, EB)) {
        continue;
      }
      sharky_u8 *ETarget = (TargetSlot == SharkySlotA) ? EA : EB;
      sharky_u8 *EOld    = (TargetSlot == SharkySlotA) ? EB : EA;
      if (!SharkyGuidEquals (ETarget, EOld)) {
        sharky_u32 TgtInact = SharkyGuidIsInactiveSlot (ETarget);
        sharky_u32 OldInact = SharkyGuidIsInactiveSlot (EOld);
        sharky_u32 OldAct   = ((SharkyReadLe64 (EOld + 48u) & SHARKY_GPT_ATTR_ACTIVE_BIT) != 0ULL) ? 1u : 0u;
        sharky_u32 TgtAct   = ((SharkyReadLe64 (ETarget + 48u) & SHARKY_GPT_ATTR_ACTIVE_BIT) != 0ULL) ? 1u : 0u;
        if ((TgtInact && !OldInact) || (!TgtInact && !OldInact && OldAct && !TgtAct)) {
          SharkySwapTypeGuid16 (ETarget, EOld);
        }
      }
      break;
    }
  }

  /* Pass 2: Update A/B GPT attributes (bits 55:48) across all *_a / *_b entries on this LUN */
  sharky_u32 Modified = 0u;
  for (sharky_u32 i = 0u; i < Npe; i++) {
    sharky_u8 *E = Entries + (sharky_usize)i * SHARKY_GPT_ENTRY_SIZE;
    SHARKY_SLOT Slot = SharkyGptEntrySlot (E);
    if (Slot == SharkySlotNone) {
      continue;
    }
    sharky_u64 Attr = SharkyReadLe64 (E + 48u);
    Attr &= ~SHARKY_GPT_ATTR_AB_MASK;
    if (Slot == TargetSlot) {
      Attr |= SHARKY_GPT_ATTR_TARGET_SLOT;
    } else {
      Attr |= SHARKY_GPT_ATTR_OLD_SLOT;
    }
    SharkyWriteLe64 (E + 48u, Attr);
    Modified++;
  }

  if (Modified == 0u) {
    return 0u;
  }

  sharky_u32 NewPecrc = SharkyCrc32 (Entries, (sharky_usize)Npe * SHARKY_GPT_ENTRY_SIZE);

  /* Update Primary GPT Header */
  SharkyWriteLe32 (PrimHdr + 88u, NewPecrc);
  SharkyWriteLe32 (PrimHdr + 16u, 0u);
  sharky_u32 NewPrimHcrc = SharkyCrc32 (PrimHdr, PrimHsz);
  SharkyWriteLe32 (PrimHdr + 16u, NewPrimHcrc);

  /* Update Backup GPT Header if provided and structurally valid */
  if (BakHdr != NULL) {
    static const sharky_u8 Sig[8] = { 'E', 'F', 'I', ' ', 'P', 'A', 'R', 'T' };
    sharky_u32 SigOk = 1u;
    for (sharky_u32 i = 0u; i < 8u; i++) {
      if (BakHdr[i] != Sig[i]) {
        SigOk = 0u;
        break;
      }
    }
    sharky_u32 BakHsz  = SharkyReadLe32 (BakHdr + 12u);
    sharky_u32 BakNpe  = SharkyReadLe32 (BakHdr + 80u);
    sharky_u32 BakPesz = SharkyReadLe32 (BakHdr + 84u);
    if (SigOk && BakHsz >= 92u && BakHsz <= 512u && BakNpe == Npe && BakPesz == SHARKY_GPT_ENTRY_SIZE) {
      SharkyWriteLe32 (BakHdr + 88u, NewPecrc);
      SharkyWriteLe32 (BakHdr + 16u, 0u);
      sharky_u32 NewBakHcrc = SharkyCrc32 (BakHdr, BakHsz);
      SharkyWriteLe32 (BakHdr + 16u, NewBakHcrc);
    }
  }

  return Modified;
}

/* Return 1 ONLY when the active slot (A or B) holds UEFI-sheng (NOT HyperOS),
 * and its boot_a/boot_b A/B attributes do not yet have prio=3|active=1|tries=7|ok=1.
 * Prevents Qualcomm ABL from decrementing tries_remaining to 0 after 7 Windows
 * reboots (since Windows does not run Android bootctrl markBootSuccessful).
 * Steady-state boots return 0 so zero UFS writes occur. NEVER touches the other slot. */
static inline sharky_u32
SharkyShouldRefreshActiveUefiSlot (
  SHARKY_SLOT         ActiveSlot,
  sharky_u64          ActiveBootAttr,
  SHARKY_BOOTIMG_KIND ActiveBootKind
  )
{
  if ((ActiveSlot != SharkySlotA && ActiveSlot != SharkySlotB) ||
      (ActiveBootKind != SharkyBootImgUefi && ActiveBootKind != SharkyBootImgDualboot)) {
    return 0u;
  }
  return ((ActiveBootAttr & SHARKY_GPT_ATTR_AB_MASK) != SHARKY_GPT_ATTR_TARGET_SLOT) ? 1u : 0u;
}

static inline sharky_u32
SharkyShouldRefreshActiveSlotA (
  SHARKY_SLOT         ActiveSlot,
  sharky_u64          BootAAttr,
  SHARKY_BOOTIMG_KIND BootAKind
  )
{
  if (ActiveSlot != SharkySlotA) {
    return 0u;
  }
  return SharkyShouldRefreshActiveUefiSlot (ActiveSlot, BootAAttr, BootAKind);
}

/* Refresh ONLY TargetSlot's (*_a or *_b) partition attributes to SHARKY_GPT_ATTR_TARGET_SLOT
 * (prio=3 | active=1 | tries=7 | successful=1 | unbootable=0) on a single LUN,
 * leaving ALL other-slot and non-slotted entries completely untouched (zero GUID swaps).
 * Returns number of modified entries (0 = already clean -> skip disk write). */
static inline sharky_u32
SharkyRefreshSlotGptLunInPlace (
  sharky_u8  *PrimHdr,
  sharky_u8  *Entries,
  sharky_u32  Npe,
  sharky_u8  *BakHdr,
  SHARKY_SLOT TargetSlot
  )
{
  if (PrimHdr == NULL || Entries == NULL || Npe == 0u || Npe > SHARKY_GPT_MAX_ENTRIES) {
    return 0u;
  }
  if (TargetSlot != SharkySlotA && TargetSlot != SharkySlotB) {
    return 0u;
  }
  sharky_u32 PrimHsz = SharkyReadLe32 (PrimHdr + 12u);
  if (PrimHsz < 92u || PrimHsz > 512u) {
    return 0u;
  }

  sharky_u32 Modified = 0u;
  for (sharky_u32 i = 0u; i < Npe; i++) {
    sharky_u8 *E = Entries + (sharky_usize)i * SHARKY_GPT_ENTRY_SIZE;
    if (SharkyGptEntrySlot (E) != TargetSlot) {
      continue;
    }
    sharky_u64 Attr = SharkyReadLe64 (E + 48u);
    if ((Attr & SHARKY_GPT_ATTR_AB_MASK) == SHARKY_GPT_ATTR_TARGET_SLOT) {
      continue;
    }
    Attr = (Attr & ~SHARKY_GPT_ATTR_AB_MASK) | SHARKY_GPT_ATTR_TARGET_SLOT;
    SharkyWriteLe64 (E + 48u, Attr);
    Modified++;
  }

  if (Modified == 0u) {
    return 0u;
  }

  sharky_u32 NewPecrc = SharkyCrc32 (Entries, (sharky_usize)Npe * SHARKY_GPT_ENTRY_SIZE);
  SharkyWriteLe32 (PrimHdr + 88u, NewPecrc);
  SharkyWriteLe32 (PrimHdr + 16u, 0u);
  SharkyWriteLe32 (PrimHdr + 16u, SharkyCrc32 (PrimHdr, PrimHsz));

  if (BakHdr != NULL) {
    static const sharky_u8 Sig[8] = { 'E', 'F', 'I', ' ', 'P', 'A', 'R', 'T' };
    sharky_u32 SigOk = 1u;
    for (sharky_u32 i = 0u; i < 8u; i++) {
      if (BakHdr[i] != Sig[i]) {
        SigOk = 0u;
        break;
      }
    }
    sharky_u32 BakHsz  = SharkyReadLe32 (BakHdr + 12u);
    sharky_u32 BakNpe  = SharkyReadLe32 (BakHdr + 80u);
    sharky_u32 BakPesz = SharkyReadLe32 (BakHdr + 84u);
    if (SigOk && BakHsz >= 92u && BakHsz <= 512u && BakNpe == Npe && BakPesz == SHARKY_GPT_ENTRY_SIZE) {
      SharkyWriteLe32 (BakHdr + 88u, NewPecrc);
      SharkyWriteLe32 (BakHdr + 16u, 0u);
      SharkyWriteLe32 (BakHdr + 16u, SharkyCrc32 (BakHdr, BakHsz));
    }
  }

  return Modified;
}

static inline sharky_u32
SharkyRefreshSlotAGptLunInPlace (
  sharky_u8  *PrimHdr,
  sharky_u8  *Entries,
  sharky_u32  Npe,
  sharky_u8  *BakHdr
  )
{
  return SharkyRefreshSlotGptLunInPlace (PrimHdr, Entries, Npe, BakHdr, SharkySlotA);
}

#endif /* SHARKY_SLOT_CORE_H */

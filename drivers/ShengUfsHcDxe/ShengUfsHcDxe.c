/** @file
  ShengUfsHcDxe.c - Open-source EDKII UFS Host Controller Protocol DXE for
  Qualcomm SM8550 (Xiaomi Pad 6S Pro / sheng) UFSHCI @ 0x01D84000.

  Pairs with MdeModulePkg UfsPassThruDxe + ScsiBusDxe + ScsiDiskDxe to expose
  internal UFS LUNs to Windows Boot Manager (bootaa64.efi) without vendor
  ClockDxe display-off regressions.
**/
#include <Uefi.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/CacheMaintenanceLib.h>
#include <Library/DebugLib.h>
#include <Library/IoLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Protocol/DevicePath.h>
#include <Protocol/UfsHostController.h>
#include <Protocol/UfsHostControllerPlatform.h>

#define SM8550_UFS_HCI_MMIO_BASE  0x01D84000ULL
#define SM8550_UFS_HCI_MMIO_SIZE  0x00004000ULL

#pragma pack(1)
typedef struct {
  VENDOR_DEVICE_PATH       Vendor;
  EFI_DEVICE_PATH_PROTOCOL End;
} SHENG_UFS_DEVICE_PATH;
#pragma pack()

static SHENG_UFS_DEVICE_PATH mUfsDevicePath = {
  {
    {
      HARDWARE_DEVICE_PATH,
      HW_VENDOR_DP,
      { (UINT8)(sizeof (VENDOR_DEVICE_PATH)), (UINT8)((sizeof (VENDOR_DEVICE_PATH)) >> 8) }
    },
    { 0x9F6B4E12, 0x8550, 0x4A1D, { 0x91, 0xA2, 0x53, 0x48, 0x45, 0x4E, 0x47, 0x01 } }
  },
  {
    END_DEVICE_PATH_TYPE,
    END_ENTIRE_DEVICE_PATH_SUBTYPE,
    { (UINT8)(sizeof (EFI_DEVICE_PATH_PROTOCOL)), 0 }
  }
};

typedef struct {
  EFI_PHYSICAL_ADDRESS  HostAddr;
  EFI_PHYSICAL_ADDRESS  BounceAddr;
  UINTN                 BouncePages;
  UINTN                 Bytes;
  EDKII_UFS_HOST_CONTROLLER_OPERATION Op;
} SHENG_UFS_MAP_INFO;

STATIC
EFI_STATUS
EFIAPI
ShengUfsGetMmioBar (
  IN  EDKII_UFS_HOST_CONTROLLER_PROTOCOL  *This,
  OUT UINTN                               *MmioBar
  )
{
  if (MmioBar == NULL) {
    return EFI_INVALID_PARAMETER;
  }
  *MmioBar = (UINTN)SM8550_UFS_HCI_MMIO_BASE;
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsAllocateBuffer (
  IN  EDKII_UFS_HOST_CONTROLLER_PROTOCOL  *This,
  IN  EFI_ALLOCATE_TYPE                   Type,
  IN  EFI_MEMORY_TYPE                     MemoryType,
  IN  UINTN                               Pages,
  OUT VOID                                **HostAddress,
  IN  UINT64                              Attributes
  )
{
  EFI_PHYSICAL_ADDRESS  Addr;
  EFI_STATUS            Status;

  if (HostAddress == NULL) {
    return EFI_INVALID_PARAMETER;
  }
  /* Allocate below 4 GiB for maximum UFSHCI DMA compatibility */
  Addr   = 0xFFFFFFFFULL;
  Status = gBS->AllocatePages (AllocateMaxAddress, MemoryType, Pages, &Addr);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  ZeroMem ((VOID *)(UINTN)Addr, EFI_PAGES_TO_SIZE (Pages));
  WriteBackInvalidateDataCacheRange ((VOID *)(UINTN)Addr, EFI_PAGES_TO_SIZE (Pages));
  *HostAddress = (VOID *)(UINTN)Addr;
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsFreeBuffer (
  IN EDKII_UFS_HOST_CONTROLLER_PROTOCOL  *This,
  IN UINTN                               Pages,
  IN VOID                                *HostAddress
  )
{
  if (HostAddress == NULL) {
    return EFI_INVALID_PARAMETER;
  }
  return gBS->FreePages ((EFI_PHYSICAL_ADDRESS)(UINTN)HostAddress, Pages);
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsMap (
  IN     EDKII_UFS_HOST_CONTROLLER_PROTOCOL   *This,
  IN     EDKII_UFS_HOST_CONTROLLER_OPERATION  Operation,
  IN     VOID                                 *HostAddress,
  IN OUT UINTN                                *NumberOfBytes,
  OUT    EFI_PHYSICAL_ADDRESS                 *DeviceAddress,
  OUT    VOID                                 **Mapping
  )
{
  SHENG_UFS_MAP_INFO    *Info;
  EFI_PHYSICAL_ADDRESS  HostPhy;
  EFI_PHYSICAL_ADDRESS  BounceAddr;
  UINTN                 BouncePages;
  EFI_STATUS            Status;

  if ((HostAddress == NULL) || (NumberOfBytes == NULL) || (DeviceAddress == NULL) || (Mapping == NULL)) {
    return EFI_INVALID_PARAMETER;
  }
  Info = AllocateZeroPool (sizeof (SHENG_UFS_MAP_INFO));
  if (Info == NULL) {
    return EFI_OUT_OF_RESOURCES;
  }
  HostPhy        = (EFI_PHYSICAL_ADDRESS)(UINTN)HostAddress;
  Info->HostAddr = HostPhy;
  Info->Bytes    = *NumberOfBytes;
  Info->Op       = Operation;

  if ((HostPhy + *NumberOfBytes) > 0x100000000ULL) {
    BouncePages = EFI_SIZE_TO_PAGES (*NumberOfBytes);
    if (BouncePages == 0) {
      BouncePages = 1;
    }
    BounceAddr = 0xFFFFFFFFULL;
    Status     = gBS->AllocatePages (AllocateMaxAddress, EfiBootServicesData, BouncePages, &BounceAddr);
    if (EFI_ERROR (Status)) {
      FreePool (Info);
      return Status;
    }
    Info->BounceAddr  = BounceAddr;
    Info->BouncePages = BouncePages;
    if (Operation != EdkiiUfsHcOperationBusMasterWrite) {
      CopyMem ((VOID *)(UINTN)BounceAddr, HostAddress, *NumberOfBytes);
    } else {
      ZeroMem ((VOID *)(UINTN)BounceAddr, *NumberOfBytes);
    }
    WriteBackInvalidateDataCacheRange ((VOID *)(UINTN)BounceAddr, *NumberOfBytes);
    MemoryFence ();
    *DeviceAddress = BounceAddr;
  } else {
    if (Operation == EdkiiUfsHcOperationBusMasterRead) {
      WriteBackDataCacheRange (HostAddress, *NumberOfBytes);
    } else {
      WriteBackInvalidateDataCacheRange (HostAddress, *NumberOfBytes);
    }
    MemoryFence ();
    *DeviceAddress = HostPhy;
  }

  *Mapping = Info;
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsUnmap (
  IN EDKII_UFS_HOST_CONTROLLER_PROTOCOL  *This,
  IN VOID                                *Mapping
  )
{
  SHENG_UFS_MAP_INFO  *Info;

  if (Mapping == NULL) {
    return EFI_SUCCESS;
  }
  Info = (SHENG_UFS_MAP_INFO *)Mapping;
  if (Info->BounceAddr != 0) {
    InvalidateDataCacheRange ((VOID *)(UINTN)Info->BounceAddr, Info->Bytes);
    MemoryFence ();
    if (Info->Op != EdkiiUfsHcOperationBusMasterRead) {
      CopyMem ((VOID *)(UINTN)Info->HostAddr, (VOID *)(UINTN)Info->BounceAddr, Info->Bytes);
    }
    gBS->FreePages (Info->BounceAddr, Info->BouncePages);
  } else if (Info->Op != EdkiiUfsHcOperationBusMasterRead) {
    InvalidateDataCacheRange ((VOID *)(UINTN)Info->HostAddr, Info->Bytes);
  }
  MemoryFence ();
  FreePool (Info);
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsFlush (
  IN EDKII_UFS_HOST_CONTROLLER_PROTOCOL  *This
  )
{
  MemoryFence ();
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsMmioRead (
  IN     EDKII_UFS_HOST_CONTROLLER_PROTOCOL        *This,
  IN     EDKII_UFS_HOST_CONTROLLER_PROTOCOL_WIDTH  Width,
  IN     UINT64                                    Offset,
  IN     UINTN                                     Count,
  IN OUT VOID                                      *Buffer
  )
{
  UINTN  i;
  UINTN  Addr;

  if ((Buffer == NULL) || (Offset >= SM8550_UFS_HCI_MMIO_SIZE)) {
    return EFI_INVALID_PARAMETER;
  }
  Addr = (UINTN)(SM8550_UFS_HCI_MMIO_BASE + Offset);
  MemoryFence ();
  for (i = 0; i < Count; i++) {
    switch (Width) {
      case EfiUfsHcWidthUint8:
        ((UINT8 *)Buffer)[i] = MmioRead8 (Addr + i);
        break;
      case EfiUfsHcWidthUint16:
        ((UINT16 *)Buffer)[i] = MmioRead16 (Addr + i * 2);
        break;
      case EfiUfsHcWidthUint32:
        ((UINT32 *)Buffer)[i] = MmioRead32 (Addr + i * 4);
        break;
      case EfiUfsHcWidthUint64:
        ((UINT64 *)Buffer)[i] = MmioRead64 (Addr + i * 8);
        break;
      default:
        return EFI_INVALID_PARAMETER;
    }
  }
  MemoryFence ();
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
ShengUfsMmioWrite (
  IN     EDKII_UFS_HOST_CONTROLLER_PROTOCOL        *This,
  IN     EDKII_UFS_HOST_CONTROLLER_PROTOCOL_WIDTH  Width,
  IN     UINT64                                    Offset,
  IN     UINTN                                     Count,
  IN OUT VOID                                      *Buffer
  )
{
  UINTN  i;
  UINTN  Addr;

  if ((Buffer == NULL) || (Offset >= SM8550_UFS_HCI_MMIO_SIZE)) {
    return EFI_INVALID_PARAMETER;
  }
  Addr = (UINTN)(SM8550_UFS_HCI_MMIO_BASE + Offset);
  MemoryFence ();
  for (i = 0; i < Count; i++) {
    switch (Width) {
      case EfiUfsHcWidthUint8:
        MmioWrite8 (Addr + i, ((UINT8 *)Buffer)[i]);
        break;
      case EfiUfsHcWidthUint16:
        MmioWrite16 (Addr + i * 2, ((UINT16 *)Buffer)[i]);
        break;
      case EfiUfsHcWidthUint32:
        MmioWrite32 (Addr + i * 4, ((UINT32 *)Buffer)[i]);
        break;
      case EfiUfsHcWidthUint64:
        MmioWrite64 (Addr + i * 8, ((UINT64 *)Buffer)[i]);
        break;
      default:
        return EFI_INVALID_PARAMETER;
    }
  }
  MemoryFence ();
  return EFI_SUCCESS;
}

STATIC EDKII_UFS_HOST_CONTROLLER_PROTOCOL mShengUfsHc = {
  ShengUfsGetMmioBar,
  ShengUfsAllocateBuffer,
  ShengUfsFreeBuffer,
  ShengUfsMap,
  ShengUfsUnmap,
  ShengUfsFlush,
  ShengUfsMmioRead,
  ShengUfsMmioWrite
};

STATIC EDKII_UFS_HC_PLATFORM_PROTOCOL mShengUfsPlatform = {
  EDKII_UFS_HC_PLATFORM_PROTOCOL_VERSION,
  NULL,
  NULL,
  EdkiiUfsCardRefClkFreqObsolete,
  TRUE,  /* SkipHceReenable: preserve ABL live UFSHCI + QMP PHY state */
  TRUE   /* SkipLinkStartup: preserve ABL live UniPro gear link */
};

EFI_STATUS
EFIAPI
ShengUfsHcDxeEntry (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_HANDLE  Handle = NULL;
  EFI_HANDLE  PlatHandle = NULL;
  EFI_STATUS  Status;
  UINT32      Cap, Ver, Hcs, Hce;

  Cap = MmioRead32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x00));
  Ver = MmioRead32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x08));
  Hcs = MmioRead32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x30));
  Hce = MmioRead32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x34));
  DEBUG ((DEBUG_ERROR, "ShengUfsHcDxe: CAP=%08x VER=%08x HCS=%08x HCE=%08x\n", Cap, Ver, Hcs, Hce));

  /* Stop ABL's old UTRL/UTMRL rings (0x60/0x80), mask IE (0x24), and clear IS (0x20) while keeping HCE=1 and UniPro link alive,
     so UfsPassThruDxe can safely reprogram UTRLBA/UTMRLBA without HCE=0 killing SM8550 QMP PHY! */
  if ((Hce & 1U) != 0) {
    MmioWrite32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x24), 0); /* IE = 0 */
    MmioWrite32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x60), 0); /* UTRLRSR = 0 */
    MmioWrite32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x80), 0); /* UTMRLRSR = 0 */
    MmioWrite32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x20), MmioRead32 ((UINTN)(SM8550_UFS_HCI_MMIO_BASE + 0x20)));
    MemoryFence ();
  }

  Status = gBS->InstallProtocolInterface (
                  &PlatHandle,
                  &gEdkiiUfsHcPlatformProtocolGuid,
                  EFI_NATIVE_INTERFACE,
                  &mShengUfsPlatform
                  );
  DEBUG ((DEBUG_ERROR, "ShengUfsHcDxe: Install UfsHcPlatform(SkipHce+SkipLink) -> %r\n", Status));

  Status = gBS->InstallMultipleProtocolInterfaces (
                  &Handle,
                  &gEfiDevicePathProtocolGuid,
                  &mUfsDevicePath,
                  &gEdkiiUfsHostControllerProtocolGuid,
                  &mShengUfsHc,
                  NULL
                  );
  DEBUG ((DEBUG_ERROR, "ShengUfsHcDxe: Installed UFSHCI @ 0x%lx -> %r\n", SM8550_UFS_HCI_MMIO_BASE, Status));
  return Status;
}

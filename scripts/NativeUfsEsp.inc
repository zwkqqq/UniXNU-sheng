// ---- NativeUfsEsp: shared ESP as an internal read/write whole-disk volume ----
// Route-2 dual boot: the shared EFI system partition is a GPT partition whose
// first bytes are a FAT32 boot sector (superfloppy, no partition map).  Expose
// exactly that GPT range to IOStorageFamily.  The OTA client verifies the
// runtime class (NativeUfsEsp), the "Native macos_esp Media" identity and the
// Internal/Virtual bus before it writes anything to the ESP.
class NativeUfsEsp : public IOBlockStorageDevice {
  OSDeclareDefaultStructors (NativeUfsEsp)
  uint64_t first = 0;        // absolute 4096-byte LBA of the GPT partition
  uint64_t bytes = 0;        // partition size, multiple of 4096
  IOLock *ioLock = nullptr;
  uint8_t *bounce = nullptr;
  bool online = false;
public:
  bool configure (uint64_t firstLba4k, uint64_t sizeBytes)
  {
    if (!sizeBytes || (sizeBytes & 4095) || firstLba4k > 0xffffffffULL) return false;
    first = firstLba4k;
    bytes = sizeBytes;
    ioLock = IOLockAlloc ();
    bounce = static_cast<uint8_t *> (IOMalloc (kDataMax));
    return ioLock && bounce;
  }
  void free () override
  {
    if (bounce) { IOFree (bounce, kDataMax); bounce = nullptr; }
    if (ioLock) { IOLockFree (ioLock); ioLock = nullptr; }
    IOBlockStorageDevice::free ();
  }
  bool start (IOService *provider) override
  {
    if (!bounce || !ioLock || !IOBlockStorageDevice::start (provider)) return false;
    OSDictionary *protocol = OSDictionary::withCapacity (2);
    OSString *location = OSString::withCString (kIOPropertyInternalKey);
    OSString *interconnect = OSString::withCString (kIOPropertyPhysicalInterconnectTypeVirtual);
    const bool identified = protocol && location && interconnect &&
        protocol->setObject (kIOPropertyPhysicalInterconnectLocationKey, location) &&
        protocol->setObject (kIOPropertyPhysicalInterconnectTypeKey, interconnect) &&
        setProperty (kIOPropertyProtocolCharacteristicsKey, protocol);
    OSSafeReleaseNULL (interconnect);
    OSSafeReleaseNULL (location);
    OSSafeReleaseNULL (protocol);
    if (!identified) return false;
    OSDictionary *characteristics = OSDictionary::withCapacity (1);
    OSString *medium = OSString::withCString (kIOPropertyMediumTypeSolidStateKey);
    if (characteristics && medium && characteristics->setObject (kIOPropertyMediumTypeKey, medium)) {
      setProperty (kIOPropertyDeviceCharacteristicsKey, characteristics);
    }
    OSSafeReleaseNULL (medium);
    OSSafeReleaseNULL (characteristics);
    online = true;
    registerService ();
    return true;
  }
  IOReturn doEjectMedia () override { return kIOReturnUnsupported; }
  IOReturn doFormatMedia (UInt64) override { return kIOReturnNotWritable; }
  UInt32 doGetFormatCapacities (UInt64 *, UInt32) const override { return 0; }
  char *getVendorString () override { return const_cast<char *> ("Native"); }
  char *getProductString () override { return const_cast<char *> ("macos_esp"); }
  char *getRevisionString () override { return const_cast<char *> ("1.0"); }
  char *getAdditionalDeviceInfoString () override { return const_cast<char *> ("UFS LUN 0 ESP window"); }
  IOReturn reportBlockSize (UInt64 *value) override { *value = 512; return kIOReturnSuccess; }
  IOReturn reportEjectability (bool *value) override { *value = false; return kIOReturnSuccess; }
  IOReturn reportMaxValidBlock (UInt64 *value) override { *value = bytes / 512 - 1; return kIOReturnSuccess; }
  IOReturn reportMediaState (bool *present, bool *changed) override {
    *present = online; if (changed) *changed = false; return kIOReturnSuccess;
  }
  IOReturn reportRemovability (bool *value) override { *value = false; return kIOReturnSuccess; }
  IOReturn reportWriteProtection (bool *value) override { *value = false; return kIOReturnSuccess; }
  IOReturn doSynchronizeCache () override { return online ? hostSyncCache () : kIOReturnNotReady; }
  IOReturn doSynchronize (UInt64, UInt64, IOOptionBits) override { return doSynchronizeCache (); }
  IOReturn getWriteCacheState (bool *value) override { *value = false; return kIOReturnSuccess; }
  IOReturn setWriteCacheState (bool) override { return kIOReturnUnsupported; }
  IOReturn doAsyncReadWrite (IOMemoryDescriptor *, UInt64, UInt64, IOStorageAttributes *, IOStorageCompletion *) override;
};
OSDefineMetaClassAndStructors (NativeUfsEsp, IOBlockStorageDevice)

// The request is in 512-byte sectors; the transport is 4096-byte LBAs.  A
// request that starts or ends in the middle of a 4 KiB block is served through
// the bounce buffer (read-modify-write), everything else goes straight through.
IOReturn NativeUfsEsp::doAsyncReadWrite (IOMemoryDescriptor *buffer, UInt64 block, UInt64 count,
                                         IOStorageAttributes *, IOStorageCompletion *completion)
{
  if (!buffer || !completion || !completion->action || !count || block > bytes / 512 ||
      count > bytes / 512 - block || buffer->getLength () < count * 512) {
    return kIOReturnBadArgument;
  }
  if (!online) return kIOReturnNotReady;
  const bool write = buffer->getDirection () != kIODirectionIn;
  UInt64 rel = block * 512, end = rel + count * 512, done = 0;
  IOReturn result = kIOReturnSuccess;
  IOLockLock (ioLock);
  while (rel < end && result == kIOReturnSuccess) {
    const UInt64 base = rel & ~4095ULL;
    UInt64 chunkEnd = end;
    if (chunkEnd - base > kDataMax) chunkEnd = base + kDataMax;
    chunkEnd = (chunkEnd + 4095) & ~4095ULL;
    const uint32_t nblocks = static_cast<uint32_t> ((chunkEnd - base) / 4096);
    const UInt64 skip = rel - base;
    const UInt64 slice = (end < chunkEnd ? end : chunkEnd) - rel;
    const bool partial = skip != 0 || end < chunkEnd;
    const uint64_t lba = first + base / 4096;
    if (!write || partial) {
      result = hostRead4k (0, lba, nblocks, bounce);
      if (result != kIOReturnSuccess) break;
    }
    if (write) {
      if (buffer->readBytes (done, bounce + skip, slice) != slice) {
        result = kIOReturnIOError;
        break;
      }
      result = hostWrite4k (0, lba, nblocks, bounce, false);
    } else if (buffer->writeBytes (done, bounce + skip, slice) != slice) {
      result = kIOReturnIOError;
      break;
    }
    done += slice;
    rel = end < chunkEnd ? end : chunkEnd;
  }
  IOLockUnlock (ioLock);
  completion->action (completion->target, completion->parameter, result, done);
  return kIOReturnSuccess;
}

// Primary GPT lookup for the ESP partition.  Independent of the root layout:
// uses its own scratch buffer so it cannot race with root-window reads.
static bool findEspWindow (const char *wanted, uint64_t *first, uint64_t *blocks)
{
  static uint8_t espScratch[16384];
  if (!wanted || !*wanted || !first || !blocks) return false;
  unsigned wlen = 0;
  while (wanted[wlen] && wlen < 36) ++wlen;
  if (hostRead4k (0, 1, 1, espScratch) != kIOReturnSuccess) return false;
  if (le32 (espScratch) != 0x20494645U || le32 (espScratch + 4) != 0x54524150U ||
      le32 (espScratch + 84) != 128) return false;
  const uint32_t headerBytes = le32 (espScratch + 12);
  if (le32 (espScratch + 8) != 0x00010000 || headerBytes < 92 || headerBytes > 4096 ||
      rootCrc32 (espScratch, headerBytes, true) != le32 (espScratch + 16)) return false;
  const uint64_t entriesLba = le64 (espScratch + 72);
  const uint32_t count = le32 (espScratch + 80), entriesCrc = le32 (espScratch + 88);
  const uint32_t entryBlocks = (count * 128 + 4095) / 4096;
  if (entriesLba < 2 || entriesLba > 64 || !count || count > 128 || entryBlocks > 4) return false;
  if (hostRead4k (0, entriesLba, entryBlocks, espScratch) != kIOReturnSuccess) return false;
  if (rootCrc32 (espScratch, count * 128) != entriesCrc) return false;
  for (uint32_t index = 0; index < count; index++) {
    const uint8_t *entry = espScratch + index * 128;
    if (!rootEntryUsed (entry)) continue;
    bool match = true;
    for (unsigned c = 0; c <= wlen; c++) {
      if (entry[56 + 2 * c] != static_cast<uint8_t> (wanted[c]) || entry[57 + 2 * c] != 0) {
        match = false;
        break;
      }
    }
    if (!match) continue;
    const uint64_t pFirst = le64 (entry + 32), pLast = le64 (entry + 40);
    if (pLast < pFirst || !pFirst || pLast - pFirst + 1 > (2ULL << 30) / 4096) return false;
    *first = pFirst;
    *blocks = pLast - pFirst + 1;
    return true;
  }
  return false;
}

static void publishEsp (IOService *owner)
{
  char name[37] = "winesp";
  PE_parse_boot_argn ("native-ufs-esp-partition", name, sizeof (name));
  uint64_t first = 0, blocks = 0;
  if (!findEspWindow (name, &first, &blocks) && !findEspWindow ("macos_esp", &first, &blocks)) {
    IOLog ("NativeUfsEsp: no ESP partition named %s or macos_esp\n", name);
    return;
  }
  if (!hostEspOpen (first, blocks)) {
    IOLog ("NativeUfsEsp: ESP window overlaps the store/log windows\n");
    return;
  }
  NativeUfsEsp *device = OSTypeAlloc (NativeUfsEsp);
  if (!device || !device->init (static_cast<OSDictionary *> (nullptr)) ||
      !device->configure (first, blocks * 4096)) {
    IOLog ("NativeUfsEsp: allocation/configuration failed\n");
    if (device) device->release ();
    return;
  }
  if (!device->attach (owner) || !device->start (owner)) {
    IOLog ("NativeUfsEsp: publish failed\n");
    return;
  }
  IOLog ("NativeUfsEsp: published macos_esp at LBA %llu, %llu blocks\n", first, blocks);
}

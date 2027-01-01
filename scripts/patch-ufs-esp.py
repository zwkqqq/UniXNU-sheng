#!/usr/bin/env python3
"""Dual-boot build patch (sheng): publish the shared ESP partition as an
internal, writable, whole-disk FAT volume via the NativeUfsEsp IOService.

The OTA updater only accepts an ESP that is published by NativeUfsEsp on an
internal virtual bus with the "macos_esp" product identity.  ShengUfs normally
publishes only read-only root windows.  This patch adds a third writable window
(the GPT "winesp" partition, or "macos_esp" on the single-system layout) and
the block device that exposes it.  Read-only to the device; edits only the
checked out drivers/ShengUfs sources in the CI working tree.
"""
from pathlib import Path

here = Path(__file__).resolve().parent

# ---- RootCommands.h: a third writable window, disjoint from store/log --------
rc = Path('drivers/ShengUfs/RootCommands.h')
t = rc.read_text()
assert 'gEspOpen' not in t, 'RootCommands.h already patched'

anchor = ('static bool gStoreOpen = false, gLogOpen = false;\n'
          'static uint64_t gStoreFirst = 0, gStoreBlocks = 0, gLogFirst = 0, gLogBlocks = 0;\n')
assert anchor in t, 'store/log globals anchor not found'
t = t.replace(anchor, anchor + '\n'
              '// ESP window: the shared EFI system partition (NativeUfsEsp).  Opened once\n'
              '// from the primary GPT, checked against the store/log windows like the others.\n'
              'static bool gEspOpen = false;\n'
              'static uint64_t gEspFirst = 0, gEspBlocks = 0;\n\n'
              'static bool hostEspOpen (uint64_t first, uint64_t blocks)\n'
              '{\n'
              '  if (gEspOpen || !blocks || first > 0xffffffffULL || blocks > 0xffffffffULL - first) return false;\n'
              '  if (gStoreOpen && first < gStoreFirst + gStoreBlocks && gStoreFirst < first + blocks) return false;\n'
              '  if (gLogOpen && first < gLogFirst + gLogBlocks && gLogFirst < first + blocks) return false;\n'
              '  gEspFirst = first;\n'
              '  gEspBlocks = blocks;\n'
              '  gEspOpen = true;\n'
              '  return true;\n'
              '}\n', 1)

old = ('static bool hostLogOpen (uint64_t first, uint64_t blocks)\n'
       '{\n'
       '  if (gLogOpen || !blocks || first > 0xffffffffULL || blocks > 0xffffffffULL - first) return false;\n'
       '  if (gStoreOpen && first < gStoreFirst + gStoreBlocks && gStoreFirst < first + blocks) return false;\n')
assert old in t, 'hostLogOpen anchor not found'
t = t.replace(old, old + '  if (gEspOpen && first < gEspFirst + gEspBlocks && gEspFirst < first + blocks) return false;\n', 1)

old = ('static bool hostInWindow (uint64_t lba, uint32_t blocks)\n'
       '{\n'
       '  if (gStoreOpen &&')
assert old in t, 'hostInWindow anchor not found'
t = t.replace(old, ('static bool hostInWindow (uint64_t lba, uint32_t blocks)\n'
                    '{\n'
                    '  if (gEspOpen && lba >= gEspFirst && lba - gEspFirst < gEspBlocks &&\n'
                    '      blocks <= gEspBlocks - (lba - gEspFirst)) return true;\n'
                    '  if (gStoreOpen &&'), 1)

old = ('static bool hostStoreOpen (uint64_t first, uint64_t blocks)\n'
       '{\n'
       '  if (gStoreOpen || !blocks || first > 0xffffffffULL || blocks > 0xffffffffULL - first) return false;\n'
       '  if (gLogOpen && first < gLogFirst + gLogBlocks && gLogFirst < first + blocks) return false;\n')
assert old in t, 'hostStoreOpen anchor not found'
t = t.replace(old, old + '  if (gEspOpen && first < gEspFirst + gEspBlocks && gEspFirst < first + blocks) return false;\n', 1)

old = 'if (!gHost.ready || (!gStoreOpen && !gLogOpen)) return kIOReturnNotReady;'
assert old in t, 'hostSyncCache anchor not found'
t = t.replace(old, 'if (!gHost.ready || (!gStoreOpen && !gLogOpen && !gEspOpen)) return kIOReturnNotReady;', 1)
rc.write_text(t)

# ---- NativeUfs.cpp: the ESP block device and its publication -----------------
nu = Path('drivers/ShengUfs/NativeUfs.cpp')
s = nu.read_text()
assert 'NativeUfsEsp' not in s, 'NativeUfs.cpp already patched'
code = (here / 'NativeUfsEsp.inc').read_text()
anchor = 'static void publishThread (void *, wait_result_t)\n'
assert anchor in s, 'publishThread anchor not found'
s = s.replace(anchor, code + '\n' + anchor, 1)
old = '  gPendingProvider->release ();  // Balanced with successful thread dispatch.\n'
assert old in s, 'publishThread release anchor not found'
s = s.replace(old, '  publishEsp (gPendingProvider);\n' + old, 1)
nu.write_text(s)
print('patched ShengUfs: NativeUfsEsp ESP block device + writable window')

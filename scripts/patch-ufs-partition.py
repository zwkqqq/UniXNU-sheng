#!/usr/bin/env python3
"""Dual-boot build patch (sheng): let ShengUfs find the root GPT partition by name
from boot-arg `native-ufs-partition=<NAME>` (default remains "userdata").

The root image is flashed to the `unixnu` partition while Android keeps `userdata`,
so the kernel must look up `unixnu`. Read-only to the device; edits only the checked
out drivers/ShengUfs sources in the CI working tree."""
from pathlib import Path

rl = Path('drivers/ShengUfs/RootLayout.h')
t = rl.read_text()
anchor = 'static bool findRootLayout (RootLayout *layout, const char **why)\n'
assert anchor in t, 'findRootLayout anchor not found'
assert 'gRootPartition' not in t, 'RootLayout.h already patched'
t = t.replace(anchor, '// Root GPT partition name, overridden by boot-arg native-ufs-partition.\n'
                      'static char gRootPartition[37] = "userdata";\n\n' + anchor, 1)
w = '  static const char wanted[] = "userdata";\n'
assert w in t, 'wanted literal not found'
t = t.replace(w, '  const char *wanted = gRootPartition;\n', 1)
l0 = ('    bool match = true;\n'
      '    for (unsigned c = 0; c < sizeof (wanted); c++) {\n'
      '      if (entry[56 + 2 * c] != static_cast<uint8_t> (wanted[c]) || entry[57 + 2 * c] != 0) {\n'
      '        match = false;\n'
      '        break;\n'
      '      }\n'
      '    }\n')
l1 = ('    bool match = true;\n'
      '    unsigned wlen = 0;\n'
      '    while (wanted[wlen]) ++wlen;\n'
      '    for (unsigned c = 0; c <= wlen; c++) {\n'
      '      if (entry[56 + 2 * c] != static_cast<uint8_t> (wanted[c]) || entry[57 + 2 * c] != 0) {\n'
      '        match = false;\n'
      '        break;\n'
      '      }\n'
      '    }\n')
assert l0 in t, 'match loop not found'
t = t.replace(l0, l1, 1)
rl.write_text(t)

nu = Path('drivers/ShengUfs/NativeUfs.cpp')
s = nu.read_text()
b = '  PE_parse_boot_argn ("native-ufs-root", &rootMode, sizeof (rootMode));\n'
assert b in s, 'native-ufs-root parse not found'
assert 'native-ufs-partition' not in s, 'NativeUfs.cpp already patched'
s = s.replace(b, b + '  PE_parse_boot_argn ("native-ufs-partition", gRootPartition, sizeof (gRootPartition));\n', 1)
nu.write_text(s)
print('patched ShengUfs: native-ufs-partition boot-arg (default userdata)')

#!/usr/bin/env python3
"""Extract files from a FAT32/FAT16 volume image by walking its directory tree.

Supports 512/1024/2048/4096-byte logical sectors, LFN, and single or multi FATs.
"""
import argparse, struct, sys
from pathlib import Path


class Fat:
    def __init__(self, path):
        self.f = open(path, 'rb')
        bs = self.f.read(4096)
        self.bps, self.spc, self.rsv, self.nf = struct.unpack_from('<HBHH', bs, 11)
        self.root_entries, = struct.unpack_from('<H', bs, 17)
        fatsz16, = struct.unpack_from('<H', bs, 22)
        self.fatsz = fatsz16 or struct.unpack_from('<I', bs, 36)[0]
        rootclus, = struct.unpack_from('<I', bs, 44)
        self.di = (self.rsv + self.nf * self.fatsz) * self.bps
        self.fat32 = self.fatsz != 0 and self.root_entries == 0
        self.root = rootclus if self.fat32 else 0
        self.f.seek(self.rsv * self.bps)
        self.fat = self.f.read(self.fatsz * self.bps)
        if not self.fat32:
            # FAT16: read root directory immediately after FATs
            self.f.seek((self.rsv + self.nf * self.fatsz) * self.bps)
            self.rootdir = self.f.read(self.root_entries * 32)
            self.di = (self.rsv + self.nf * self.fatsz) * self.bps + self.root_entries * 32
        else:
            self.rootdir = None

    def next(self, c):
        if self.fat32:
            return struct.unpack_from('<I', self.fat, c * 4)[0] & 0x0FFFFFFF
        return struct.unpack_from('<H', self.fat, c * 2)[0] & 0xFFFF

    def chain(self, c):
        out = []
        seen = set()
        while 2 <= c < 0x0FFFFFF0 and c not in seen:
            seen.add(c)
            out.append(c)
            c = self.next(c)
        return out

    def read_chain(self, c, size=None):
        out = bytearray()
        for cl in self.chain(c):
            self.f.seek(self.di + (cl - 2) * self.spc * self.bps)
            out += self.f.read(self.spc * self.bps)
        return bytes(out[:size]) if size is not None else bytes(out)

    def read_dir(self, is_root=False):
        raw = self.rootdir if (is_root and self.rootdir is not None) else self.read_chain(self.root if is_root else c)
        return raw

    def walk(self, cl, prefix, results):
        raw = self.read_chain(cl) if cl else self.rootdir
        lfn = []
        for i in range(0, len(raw), 32):
            e = raw[i:i + 32]
            if e[0] == 0:
                break
            if e[0] == 0xE5:
                lfn = []
                continue
            if e[11] == 0x0F:
                lfn.append(e)
                continue
            parts = list(reversed(lfn))
            lfn = []
            if parts:
                units = []
                for le in parts:
                    units += list(struct.unpack_from('<5H', le, 1)) + list(struct.unpack_from('<6H', le, 14)) + list(struct.unpack_from('<2H', le, 28))
                name = ''.join(chr(u) for u in units if u not in (0, 0xFFFF))
            else:
                name = e[0:8].decode('cp437').rstrip()
                ext = e[8:11].decode('cp437').rstrip()
                if ext:
                    name += '.' + ext
            hi, = struct.unpack_from('<H', e, 20)
            lo, = struct.unpack_from('<H', e, 26)
            c = (hi << 16) | lo
            size, = struct.unpack_from('<I', e, 28)
            full = prefix + name
            if name in ('.', '..'):
                continue
            if e[11] & 0x10:
                results[full + '/'] = None
                self.walk(c, full + '/', results)
            else:
                results[full] = (c, size)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('image', type=Path)
    ap.add_argument('prefix', help='directory prefix inside the FAT volume, e.g. /EFI/UniXNU/Payloads/')
    ap.add_argument('out', type=Path)
    ap.add_argument('--list', action='store_true')
    a = ap.parse_args()
    fat = Fat(a.image)
    print(f'bps={fat.bps} spc={fat.spc} fat32={fat.fat32} root={fat.root} data={fat.di}')
    res = {}
    fat.walk(fat.root, '/', res)
    for k, v in sorted(res.items()):
        if v is None:
            print('[DIR] ', k)
        else:
            print('[FILE]', k, v[1])
    if a.list:
        return
    n = 0
    for k, v in res.items():
        if v is None or not k.startswith(a.prefix):
            continue
        rel = k[len(a.prefix):]
        if not rel:
            continue
        dst = a.out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(fat.read_chain(v[0], v[1]))
        print('extracted', rel, v[1], '->', dst)
        n += 1
    if not n:
        raise SystemExit('no files matched ' + a.prefix)


if __name__ == '__main__':
    main()

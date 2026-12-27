#!/usr/bin/env python3
# Self-test for slotflip: builds a synthetic 4096-byte-sector GPT image with A/B pairs,
# runs `slotflip status|b|status|b|a` via the host binary, and independently verifies
# GPT CRCs, TypeGUID swaps and attribute values.
import os, struct, subprocess, sys, zlib, tempfile

SEC = 4096
INACTIVE_GUID = bytes.fromhex('d46c0377d503bb428ed137e5a88baa34')  # 77036cd4-03d5-42bb-8ed1-37e5a88baa34 (LE mixed)
ACTIVE_GUID = bytes.fromhex('00112233445566778899aabbccddeeff')
ATTR_TARGET = 0x007F000000000000
ATTR_OLD = 0x007A000000000000


def guid_mixed(s):
    # s in canonical 8-4-4-4-12; produce mixed-endian (LE first 3 fields) bytes
    h = s.replace('-', '')
    a = bytes.fromhex(h[:8])[::-1]
    b = bytes.fromhex(h[8:12])[::-1]
    c = bytes.fromhex(h[12:16])[::-1]
    d = bytes.fromhex(h[16:32])
    return a + b + c + d


INACTIVE_GUID = guid_mixed('77036cd4-03d5-42bb-8ed1-37e5a88baa34')
ACTIVE_GUID = guid_mixed('11223344-5566-7788-99aa-bbccddeeff01')


def entry(name, type_guid, first, last, attrs):
    e = bytearray(128)
    e[0:16] = type_guid
    e[16:32] = guid_mixed('aabbccdd-eeff-0011-2233-445566778899')
    struct.pack_into('<Q', e, 32, first)
    struct.pack_into('<Q', e, 40, last)
    struct.pack_into('<Q', e, 48, attrs)
    nm = name.encode('utf-16le')
    e[56:56 + len(nm)] = nm
    return bytes(e)


def make_gpt(slot_b_active):
    npe, esz = 16, 128
    eblocks = (npe * esz + SEC - 1) // SEC
    total = 2048
    img = bytearray(total * SEC)
    # LBA0: protective MBR (signature only)
    img[510:512] = b'\x55\xaa'
    ents = bytearray(eblocks * SEC)
    a_attr = ATTR_OLD if slot_b_active else ATTR_TARGET
    b_attr = ATTR_TARGET if slot_b_active else ATTR_OLD
    a_guid = INACTIVE_GUID if slot_b_active else ACTIVE_GUID
    b_guid = ACTIVE_GUID if slot_b_active else INACTIVE_GUID
    pairs = [
        ('boot_a', 'boot_b', a_guid, b_guid, a_attr, b_attr, 40),
        ('system_a', 'system_b', a_guid, b_guid, a_attr, b_attr, 200),
    ]
    idx = 0
    for an, bn, ag, bg, aa, ba, start in pairs:
        ents[idx * esz:(idx + 1) * esz] = entry(an, ag, start, start + 50, aa); idx += 1
        ents[idx * esz:(idx + 1) * esz] = entry(bn, bg, start + 51, start + 100, ba); idx += 1
    # an unrelated non-slotted partition
    ents[idx * esz:(idx + 1) * esz] = entry('unixnu', ACTIVE_GUID, 1000, 1900, 0x0000000000000001)

    def header(my_lba, alt_lba, pelba):
        h = bytearray(SEC)
        h[0:8] = b'EFI PART'
        struct.pack_into('<I', h, 8, 0x00010000)
        struct.pack_into('<I', h, 12, 92)
        struct.pack_into('<I', h, 16, 0)  # crc placeholder
        struct.pack_into('<I', h, 20, 0)
        struct.pack_into('<Q', h, 24, my_lba)
        struct.pack_into('<Q', h, 32, alt_lba)
        struct.pack_into('<Q', h, 40, 34)
        struct.pack_into('<Q', h, 48, total - 34)
        h[56:72] = guid_mixed('00112233-4455-6677-8899-aabbccddeeff')
        struct.pack_into('<Q', h, 72, pelba)
        struct.pack_into('<I', h, 80, npe)
        struct.pack_into('<I', h, 84, esz)
        struct.pack_into('<I', h, 88, zlib.crc32(ents[:npe * esz]) & 0xffffffff)
        struct.pack_into('<I', h, 16, zlib.crc32(h[:92]) & 0xffffffff)
        return bytes(h)

    prim = header(1, total - 1, 2)
    bak_pelba = total - 1 - eblocks
    bak = header(total - 1, 1, bak_pelba)
    img[SEC:2 * SEC] = prim
    img[2 * SEC:2 * SEC + len(ents)] = ents
    img[bak_pelba * SEC:bak_pelba * SEC + len(ents)] = ents
    img[(total - 1) * SEC:total * SEC] = bak
    return bytes(img), total, eblocks, npe, total - 1, bak_pelba


def parse_and_check(data, total, eblocks, npe):
    def hdr(lba):
        return data[lba * SEC:(lba + 1) * SEC]
    p = hdr(1)
    assert p[0:8] == b'EFI PART', 'primary sig'
    hsz = struct.unpack_from('<I', p, 12)[0]
    hcrc = struct.unpack_from('<I', p, 16)[0]
    tmp = bytearray(p[:hsz]); struct.pack_into('<I', tmp, 16, 0)
    assert zlib.crc32(tmp) & 0xffffffff == hcrc, 'primary hdr crc'
    pelba = struct.unpack_from('<Q', p, 72)[0]
    pecrc = struct.unpack_from('<I', p, 88)[0]
    ents = data[pelba * SEC:pelba * SEC + eblocks * SEC]
    assert zlib.crc32(ents[:npe * 128]) & 0xffffffff == pecrc, 'primary entries crc'
    b = hdr(total - 1)
    assert b[0:8] == b'EFI PART', 'backup sig'
    bhsz = struct.unpack_from('<I', b, 12)[0]
    bcrc = struct.unpack_from('<I', b, 16)[0]
    tmp = bytearray(b[:bhsz]); struct.pack_into('<I', tmp, 16, 0)
    assert zlib.crc32(tmp) & 0xffffffff == bcrc, 'backup hdr crc'
    bp = struct.unpack_from('<Q', b, 72)[0]
    assert struct.unpack_from('<I', b, 88)[0] == pecrc, 'backup pecrc'
    bents = data[bp * SEC:bp * SEC + eblocks * SEC]
    assert zlib.crc32(bents[:npe * 128]) & 0xffffffff == pecrc, 'backup entries crc'
    out = {}
    for i in range(npe):
        e = ents[i * 128:(i + 1) * 128]
        if not any(e[:16]):
            continue
        nm = e[56:128].decode('utf-16le').split('\x00')[0]
        out[nm] = (bytes(e[:16]), struct.unpack_from('<Q', e, 48)[0])
    return out


def run(binary, *args, expect_ok=True):
    r = subprocess.run([binary, *args], capture_output=True, text=True,
                       env=dict(os.environ, SLOTFLIP_TEST='1'))
    print('$ slotflip', ' '.join(args), '->', r.returncode)
    print(r.stdout.rstrip())
    if r.stderr.strip():
        print('STDERR:', r.stderr.rstrip())
    if expect_ok and r.returncode != 0:
        raise SystemExit('command failed')
    return r.stdout


def main():
    binary = sys.argv[1]
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'gpt.img')
    data, total, eblocks, npe, alt, bakpelba = make_gpt(False)
    open(path, 'wb').write(data)

    out = run(binary, 'status', path)
    assert 'active=A' in out, 'initial status should be A'

    out = run(binary, 'b', path)
    assert 'target slot B' in out and 'verify ok' in out, 'switch to B failed'
    st = parse_and_check(open(path, 'rb').read(), total, eblocks, npe)
    assert st['boot_b'][1] == ATTR_TARGET and st['boot_a'][1] == ATTR_OLD, 'boot attrs ' + str(st)
    assert st['system_b'][1] == ATTR_TARGET and st['system_a'][1] == ATTR_OLD, 'system attrs'
    assert st['boot_b'][0] == ACTIVE_GUID and st['boot_a'][0] == INACTIVE_GUID, 'boot guids'
    assert st['system_b'][0] == ACTIVE_GUID and st['system_a'][0] == INACTIVE_GUID, 'system guids'
    assert st['unixnu'][0] == ACTIVE_GUID and st['unixnu'][1] == 1, 'unrelated entry touched'

    out = run(binary, 'status', path)
    assert 'active=B' in out, 'status should be B'

    out = run(binary, 'b', path)
    assert 'active=B' in out, 'repeat B should stay B'

    out = run(binary, 'a', path)
    assert 'active=A' in out and 'verify ok' in out, 'switch back to A failed'
    st = parse_and_check(open(path, 'rb').read(), total, eblocks, npe)
    assert st['boot_a'][1] == ATTR_TARGET and st['boot_b'][1] == ATTR_OLD, 'A attrs'
    assert st['boot_a'][0] == ACTIVE_GUID and st['boot_b'][0] == INACTIVE_GUID, 'A guids'
    print('SELFTEST OK')


if __name__ == '__main__':
    main()

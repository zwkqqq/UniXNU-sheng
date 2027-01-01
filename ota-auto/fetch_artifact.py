#!/usr/bin/env python3
"""Fetch selected members of the GitHub Actions artifact zip via HTTP Range.

Like fetch_zip_member.py, but refreshes the short-lived signed URL through the
GitHub API whenever the CDN answers 403 (signature expired). Skips members that
are already present with the right size, so a failed download can be resumed.
"""
import http.client, json, os, struct, sys, threading, time, urllib.error, urllib.parse, urllib.request, zlib
from concurrent.futures import ThreadPoolExecutor

TOK = os.environ["OTA_PAT"]
REPO = "zwkqqq/UniXNU-sheng"
RUN = int(sys.argv[1])
OUTDIR = sys.argv[2]
WANT = sys.argv[3:]

H = {"Authorization": "Bearer " + TOK, "Accept": "application/vnd.github+json",
     "User-Agent": "unixnu-v12"}
LOCK = threading.Lock()
HOST = ""
PATH = ""


def get_signed():
    r = urllib.request.Request(f"https://api.github.com/repos/{REPO}/actions/runs/{RUN}/artifacts",
                               headers=H)
    arts = json.load(urllib.request.urlopen(r, timeout=45))["artifacts"]
    art = next(a for a in arts if a["name"] == (os.environ.get("ART_NAME") or "sheng-macos-27"))
    req = urllib.request.Request(art["archive_download_url"],
                                 headers={"Authorization": "Bearer " + TOK,
                                          "User-Agent": "unixnu-v12"})
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        urllib.request.build_opener(NoRedirect).open(req, timeout=30)
        raise RuntimeError("no redirect")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location")
        if not loc:
            raise RuntimeError("no Location: %s" % e.code)
    return loc


def refresh():
    global HOST, PATH
    with LOCK:
        u = get_signed()
        p = urllib.parse.urlparse(u)
        HOST, PATH = p.hostname, (p.path + ("?" + p.query if p.query else ""))
        print(time.strftime("%H:%M:%S"), "refreshed signed URL", flush=True)


def rng(start, end):
    for attempt in range(10):
        try:
            host, path = HOST, PATH
            c = http.client.HTTPSConnection(host, timeout=60)
            c.request("GET", path, headers={"Range": f"bytes={start}-{end}"})
            r = c.getresponse()
            data = r.read()
            c.close()
            if r.status in (206, 200) and len(data) == (end - start + 1):
                return data
            print("range short", r.status, len(data), file=sys.stderr, flush=True)
            if r.status in (401, 403):
                refresh()
        except Exception as e:
            print("range retry", repr(e), file=sys.stderr, flush=True)
        time.sleep(1 + min(attempt, 5))
    raise RuntimeError(f"range failed {start}-{end}")


def fetch_parallel(total_start, total_len, nconn=int(os.environ.get("DL_THREADS", "3"))):
    chunk = 1024 * 1024
    jobs = []
    off = total_start
    end_all = total_start + total_len - 1
    while off <= end_all:
        e = min(off + chunk - 1, end_all)
        jobs.append((off, e))
        off = e + 1
    out = bytearray(total_len)
    with ThreadPoolExecutor(max_workers=nconn) as ex:
        futs = {ex.submit(rng, s, e): (s, e) for s, e in jobs}
        for f in futs:
            (s, e) = futs[f]
            data = f.result()
            out[s - total_start: e - total_start + 1] = data
    return bytes(out)


def get_total():
    c = http.client.HTTPSConnection(HOST, timeout=30)
    c.request("GET", PATH, headers={"Range": "bytes=0-0"})
    r = c.getresponse()
    cr = r.getheader("Content-Range")
    r.read(); c.close()
    return int(cr.split("/")[1])


def read_central_directory():
    total = get_total()
    print("zip total", total, flush=True)
    tail_len = min(262144, total)
    tail = rng(total - tail_len, total - 1)
    base = total - tail_len
    i = tail.rfind(b"PK\x05\x06")
    assert i >= 0, "EOCD not found"
    (_, dsk, cd_dsk, n_this, n_total, cd_size, cd_off, clen) = struct.unpack_from("<IHHHHIIH", tail, i)
    if n_total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:
        # ZIP64: locator sits right before the classic EOCD
        li = i - 20
        assert tail[li:li+4] == b"PK\x06\x07", "zip64 locator not found"
        z_off = struct.unpack_from("<Q", tail, li + 8)[0]
        if not (base <= z_off and z_off + 56 <= total):
            z = rng(z_off, z_off + 55)
        else:
            z = tail[z_off - base: z_off - base + 56]
        assert z[:4] == b"PK\x06\x06", "zip64 EOCD not found"
        (_, _sz, _vm, _vn, _d, _cd, n_this, n_total, cd_size, cd_off) = struct.unpack_from("<IQHHIIQQQQ", z, 0)
        print("zip64 entries", n_total, "cd_off", cd_off, "cd_size", cd_size, flush=True)
    else:
        print("entries", n_total, "cd_off", cd_off, "cd_size", cd_size, flush=True)
    parts = []
    pos = cd_off
    left = cd_size
    while left > 0:
        n = min(left, 32 * 1024 * 1024)
        parts.append(rng(pos, pos + n - 1))
        pos += n
        left -= n
    cd = b"".join(parts)
    p = 0
    entries = []
    for _ in range(n_total):
        assert cd[p:p+4] == b"PK\x01\x02", p
        (ver, vneed, flags, method, mtime, mdate, crc, csize, usize, nlen, elen, clen2,
         dsk2, iattr, eattr, loff) = struct.unpack_from("<HHHHHHIIIHHHHHII", cd, p + 4)
        name = cd[p+46:p+46+nlen].decode("utf-8", "replace")
        extra = cd[p+46+nlen:p+46+nlen+elen]
        if usize == 0xFFFFFFFF or csize == 0xFFFFFFFF or loff == 0xFFFFFFFF:
            q = 0
            while q + 4 <= len(extra):
                hid, hsz = struct.unpack_from("<HH", extra, q)
                body = extra[q+4:q+4+hsz]
                if hid == 0x0001:
                    t = 0
                    if usize == 0xFFFFFFFF:
                        usize = struct.unpack_from("<Q", body, t)[0]; t += 8
                    if csize == 0xFFFFFFFF:
                        csize = struct.unpack_from("<Q", body, t)[0]; t += 8
                    if loff == 0xFFFFFFFF:
                        loff = struct.unpack_from("<Q", body, t)[0]; t += 8
                q += 4 + hsz
        entries.append(dict(name=name, method=method, csize=csize, usize=usize, loff=loff, crc=crc))
        p += 46 + nlen + elen + clen2
    return entries


def main():
    if os.environ.get("LIST_ONLY"):
        refresh()
        for e in read_central_directory():
            print(f"{e['name']}  usize={e['usize']} csize={e['csize']} method={e['method']} crc={e['crc']:08x} loff={e['loff']}", flush=True)
        return
    refresh()
    entries = read_central_directory()
    os.makedirs(OUTDIR, exist_ok=True)
    for e in entries:
        if e["name"] not in WANT:
            continue
        out = os.path.join(OUTDIR, os.path.basename(e["name"]))
        if os.path.isfile(out) and os.path.getsize(out) == e["usize"]:
            print("skip", e["name"], e["usize"], flush=True)
            continue
        lh = rng(e["loff"], e["loff"] + 29)
        assert lh[:4] == b"PK\x03\x04"
        nlen, elen = struct.unpack_from("<HH", lh, 26)
        data_start = e["loff"] + 30 + nlen + elen
        t0 = time.time()
        comp = fetch_parallel(data_start, e["csize"])
        if e["method"] == 0:
            data = comp
        elif e["method"] == 8:
            data = zlib.decompress(comp, -15)
        else:
            raise RuntimeError("method " + str(e["method"]))
        assert len(data) == e["usize"], (len(data), e["usize"])
        assert zlib.crc32(data) & 0xffffffff == e["crc"], "crc mismatch"
        open(out, "wb").write(data)
        print(f"saved {out} {len(data)} in {time.time()-t0:.1f}s", flush=True)
    print("FETCH_OK", flush=True)


if __name__ == "__main__":
    main()

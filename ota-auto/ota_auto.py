#!/usr/bin/env python3
"""Cloud-side OTA channel maintainer for zwkqqq/UniXNU-sheng (route-2 dual boot).

Runs inside the scheduled GitHub Actions workflow ota-auto.yml on an ubuntu runner.
No local machine, no device access.  Everything is done through the GitHub API
and the OTA publisher's ssh-keygen signature.

Flow:
  check:  compare upstream zus12873/unixnu-huanmeng /releases/latest with our
          zwkqqq/UniXNU-sheng /releases/latest
  auto:   1) ota_sync.run_sync() ports official UniXNU / UniXNU-sheng updates
             into an isolated verification branch (whitelisted incremental
             diff, protected dual-boot blobs byte-checked, core pin bump);
          2) macos-lab.yml builds that branch as a gate; only success promotes
             huanmeng-build3;
          3) reuse that build's artifact -> range-download data.dbr/payload.img/
             manifest -> rebuild the EFI stage -> pack+sign a new OTA release
             -> publish it, verify the live manifest and auto-push to the tablet.
          If no sync happened, fall back to the huanmeng release / manual
          build-branch triggers.

Hard rules (same as the local workflow):
  * never copy the upstream ota-*.tar.gz into our channel: upstream payloads do
    not contain NativeUfsEsp / native-ufs-partition=unixnu and would break the
    dual boot.  Always rebuild from our patched fork.
  * never touch the tablet (no adb/fastboot/dd, no ESP or cfg edits).
  * shipped unixnu.toml must be the 5-entry menu with default="xnu".
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import ota_sync

REPO = "zwkqqq/UniXNU-sheng"
UPSTREAM = "zus12873/unixnu-huanmeng"
UNIXNU_MAIN = "UniXNU/UniXNU"             # the actual project upstream
UNIXNU_DEVICE = "UniXNU/UniXNU-sheng"     # official sheng device repo / pins
BRANCH = "huanmeng-build3"
LAB_WORKFLOW = "macos-lab.yml"
LAB_WORKFLOW_ID = 465054695
ART_NAME = "sheng-macos-27"
BASE_EPOCH = 8          # 27.3.4 local plan; never go below it
HERE = Path(__file__).resolve().parent
WORK = Path(os.environ.get("OTA_WORK", "/tmp/ota-auto-work"))
UA = {"Accept": "application/vnd.github+json", "User-Agent": "unixnu-ota-auto"}


def log(*a):
    print(*a, flush=True)


def tok():
    t = os.environ.get("OTA_PAT", "").strip()
    if not t:
        raise SystemExit("OTA_PAT missing")
    return t


def api(url, method="GET", data=None, raw=False, timeout=120):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={**UA, "Authorization": "Bearer " + tok(),
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
        return b if raw else json.loads(b)


def gh(path, **kw):
    return api("https://api.github.com" + path, **kw)


def repo_api(path, **kw):
    return gh(f"/repos/{REPO}{path}", **kw)


def latest(repo):
    try:
        return gh(f"/repos/{repo}/releases/latest")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def version_of(tag):
    if not tag:
        return "0"
    m = re.search(r"(\d+(?:\.\d+)+)", tag)
    return m.group(1) if m else "0"


def vtuple(v):
    return tuple(int(x) for x in v.split(".") if x.isdigit())


def download_asset(aid):
    """Release assets must be fetched with Accept: application/octet-stream."""
    url = f"https://api.github.com/repos/{REPO}/releases/assets/{aid}"
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, method="GET",
                                         headers={"Authorization": "Bearer " + tok(),
                                                  "Accept": "application/octet-stream",
                                                  "User-Agent": "unixnu-ota-auto"})
            with urllib.request.urlopen(req, timeout=600) as r:
                return r.read()
        except Exception as e:
            last = e
            log("[!] asset download retry", attempt, repr(e)[:160])
            time.sleep(3 * (attempt + 1))
    raise last


_MANIFEST = None


def live_manifest(rel=None):
    """Read the live manifest via the release asset API, with public mirrors as fallback."""
    global _MANIFEST
    if _MANIFEST is not None:
        return _MANIFEST
    if rel and any(a["name"] == "manifest.json" for a in rel["assets"]):
        try:
            aid = next(a["id"] for a in rel["assets"] if a["name"] == "manifest.json")
            _MANIFEST = json.loads(download_asset(aid))
            return _MANIFEST
        except Exception as ex:
            log("[!] asset manifest failed, trying mirrors:", repr(ex)[:160])
    url = f"https://github.com/{REPO}/releases/latest/download/manifest.json"
    for m in ("https://ghproxy.net/", "https://gh-proxy.com/", "https://ghfast.top/"):
        try:
            req = urllib.request.Request(m + url, headers={"User-Agent": "unixnu-ota-auto"})
            with urllib.request.urlopen(req, timeout=60) as r:
                _MANIFEST = json.loads(r.read())
            log("[i] live manifest via", m)
            return _MANIFEST
        except Exception as ex:
            log("[!] mirror manifest failed", m, repr(ex)[:120])
    _MANIFEST = {}
    return _MANIFEST


def own_epoch(rel):
    e = live_manifest(rel).get("version_epoch", 0)
    return int(e) if isinstance(e, int) and e >= 0 else 0


def head_of(repo, branch):
    try:
        return gh(f"/repos/{repo}/commits/{branch}").get("sha", "")
    except Exception as ex:
        log("[!] head_of failed", repo, branch, repr(ex)[:140])
        return ""


def own_source_commit(rel):
    """The commit recorded in the live manifest (what the shipped OTA was built from)."""
    return live_manifest(rel).get("source", {}).get("commit", "")


def check():
    up, own = latest(UPSTREAM), latest(REPO)
    up_tag = (up or {}).get("tag_name", "")
    own_tag = (own or {}).get("tag_name", "")
    up_v, own_v = version_of(up_tag), version_of(own_tag)
    rel_newer = vtuple(up_v) > vtuple(own_v)

    # Watch the UniXNU project itself, not only a downstream OTA release tag.
    ux_head = head_of(UNIXNU_MAIN, "main")
    dev_head = head_of(UNIXNU_DEVICE, "main")
    build_head = head_of(REPO, BRANCH)
    packed = own_source_commit(own)
    # Only our own patched build branch may trigger an unattended rebuild:
    # the official tree has no ShengUfs / NativeUfsEsp dual-boot patches.
    build_newer = bool(build_head and packed and build_head != packed)

    log(f"unixnu   {UNIXNU_MAIN}: {ux_head[:12]}")
    log(f"device   {UNIXNU_DEVICE}: {dev_head[:12]}")
    log(f"huanmeng {UPSTREAM}: {up_tag} ({up_v}) published {(up or {}).get('published_at','')}")
    log(f"build    {REPO}@{BRANCH}: {build_head[:12]}")
    log(f"packed   source.commit: {packed[:12]}")
    log(f"channel  {REPO}: {own_tag} ({own_v}) epoch={own_epoch(own)}")
    reason = "upstream-release" if rel_newer else ("build-branch" if build_newer else "")
    log(f"need_build={str(bool(reason)).lower()} reason={reason or 'none'}")
    return bool(reason), up_v, own_v, own, reason


def dispatch(ref=None):
    ref = ref or BRANCH
    log("[*] dispatching", LAB_WORKFLOW, "on", ref)
    repo_api(f"/actions/workflows/{LAB_WORKFLOW}/dispatches", method="POST",
             data={"ref": ref, "inputs": {"root_storage": "true"}})
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30))


def find_run(since, head_branch=None):
    """Find the macos-lab run created right after our dispatch."""
    head_branch = head_branch or BRANCH
    for attempt in range(20):
        runs = repo_api("/actions/runs?per_page=30")["workflow_runs"]
        for r in runs:
            if (r.get("workflow_id") == LAB_WORKFLOW_ID and r.get("head_branch") == head_branch
                    and r.get("created_at", "") >= since
                    and r.get("event") == "workflow_dispatch"):
                return r["id"]
        time.sleep(15)
    raise SystemExit("dispatched run not found")


def wait_run(run_id, limit_min=120):
    log("[*] waiting for run", run_id)
    t0 = time.time()
    while time.time() - t0 < limit_min * 60:
        r = repo_api(f"/actions/runs/{run_id}")
        if r["status"] == "completed":
            log("[*] run", run_id, "conclusion", r["conclusion"])
            if r["conclusion"] != "success":
                raise SystemExit(f"build failed: {r['conclusion']} {r['html_url']}")
            return r
        log("    status", r["status"], "elapsed", int(time.time() - t0), "s")
        time.sleep(60)
    raise SystemExit("build timeout")


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def run(cmd, **kw):
    log("+", " ".join(str(x) for x in cmd))
    return subprocess.run(cmd, check=True, **kw)


def fetch_inputs(run_id):
    outdir = WORK / "inputs"
    outdir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "ART_NAME": ART_NAME}
    run([sys.executable, str(HERE / "fetch_artifact.py"), str(run_id), str(outdir),
         "data.dbr", "payload.img", "package.manifest.json"], env=env)
    man = json.loads((outdir / "package.manifest.json").read_text())
    cmdline = man["kernel_command_line"]
    assert "native-ufs-partition=unixnu" in cmdline.split(), "dual-boot cmdline patch missing"
    assert sha(outdir / "payload.img") == man["outputs"]["payload.img"]["sha256"], "payload.img sha mismatch"
    seed = man["runtime"]["inputs"]["data_ramdisk"]
    assert sha(outdir / "data.dbr") == seed, "data.dbr seed mismatch"
    log("[OK] CI inputs verified; cmdline", len(cmdline), "bytes, seed", seed[:12])
    return outdir, man, cmdline


def build_toml(cmdline):
    tpl = (HERE / "unixnu.template.toml").read_text(encoding="utf-8")
    out, n = [], 0
    for ln in tpl.splitlines(keepends=True):
        if ln.startswith('args = "'):
            ln = f'args = "{cmdline}"\n'
            n += 1
        out.append(ln)
    if n != 2:
        raise SystemExit(f"expected 2 args lines in template, got {n}")
    s = "".join(out)
    s = s.replace('confirm_args = ["data-reset=1 aks-data-identity=2"]', 'confirm_args = ["data-reset=1"]')
    assert 'default = "hyperos"' in s
    return s.replace('default = "hyperos"', 'default = "xnu"', 1)


def assemble_stage(outdir, cmdline):
    stage = WORK / "stage" / "EFI" / "UniXNU"
    if (WORK / "stage").exists():
        shutil.rmtree(WORK / "stage")
    stage.mkdir(parents=True)
    pay = stage / "Payloads"
    pay.mkdir()
    run([sys.executable, str(HERE / "fat_extract.py"), str(outdir / "payload.img"),
         "/EFI/UniXNU/Payloads/", str(pay)])
    ref = WORK / "ci-toml"
    run([sys.executable, str(HERE / "fat_extract.py"), str(outdir / "payload.img"),
         "/EFI/UniXNU/", str(ref)])
    k = pay / "kernel.macho"
    binary = k.read_bytes()
    for marker in (b"NativeUfsEsp", b"macos_esp", b"native-ufs-partition"):
        log("kernel marker", marker.decode(), binary.count(marker))
    if binary.count(b"NativeUfsEsp") < 1 or binary.count(b"macos_esp") < 1:
        raise SystemExit("NativeUfsEsp ESP driver missing from sealed kernel - refusing to publish")
    hm = json.loads((pay / "kernel.macho.crypto-hmac.json").read_text())
    assert sha(k) == hm["kernel_sha256"], "sealed kernel hash mismatch"
    shutil.copyfile(outdir / "data.dbr", pay / "scratch-data.img")
    toml = build_toml(cmdline)
    assert 'default = "xnu"' in toml and 'data-reset=1 ' not in toml
    (stage / "unixnu.toml").write_text(toml, encoding="utf-8", newline="\n")
    log("[OK] stage assembled", len(list(pay.iterdir())), "payload files")
    return WORK / "stage"


def pack(version, epoch, stage):
    priv = WORK / "ota_ed25519"
    priv.write_bytes(os.environ["OTA_ED25519_PRIV"].encode())
    priv.chmod(0o600)
    dist = WORK / "dist"
    if dist.exists():
        shutil.rmtree(dist)
    head = repo_api(f"/git/ref/heads/{BRANCH}")["object"]["sha"]
    notes = (f"UniXNU macOS OTA {version}（路线 2 双系统通道，云端定时发布）："
             "由 huanmeng-build3 分支重编译，保留 NativeUfsEsp ESP 驱动与 "
             "native-ufs-partition=unixnu；仅更新内核与启动载荷，不触碰用户数据，"
             "sharky-boot.cfg 与 unixnu.toml 的 default=xnu 保持不变。")
    run([sys.executable, str(HERE / "ota-publish.py"), "pack",
         "--stage", str(stage), "--license-root", str(HERE / "licroot"),
         "--version", version, "--version-epoch", str(epoch),
         "--base-os", "macOS 27.3 (26C5035r)", "--out", str(dist),
         "--privkey", str(priv), "--mode", "public-oss", "--repo", REPO,
         "--mirrors", "https://gh-proxy.com/,https://ghfast.top/",
         "--source-url", f"https://github.com/{REPO}", "--source-commit", head,
         "--notes", notes])
    run([sys.executable, str(HERE / "ota-publish.py"), "verify", "--dir", str(dist)])
    man = json.loads((dist / "manifest.json").read_text())
    assert man["version"] == version and int(man.get("version_epoch", 0)) == epoch
    log("[OK] packed", version, "epoch", epoch, "vroot", man["required_vroot_sha256"][:12])
    return dist, notes


def publish(version, dist, notes):
    tag = "ota-v" + version
    rel = repo_api("/releases", method="POST",
                   data={"tag_name": tag, "target_commitish": BRANCH,
                         "name": f"UniXNU macOS OTA {version}", "body": notes,
                         "draft": False, "prerelease": False, "make_latest": "true"})
    log("[OK] release", rel["id"], rel["html_url"])
    up = rel["upload_url"].split("{")[0]
    names = ["manifest.json", "manifest.json.sig", f"ota-{version}.tar.gz", "SHA256SUMS.txt",
             "ota_ed25519.pub"]
    for name in names:
        p = dist / name
        if not p.is_file():
            continue
        data = p.read_bytes()
        url = up + "?name=" + urllib.parse.quote(name)
        for attempt in range(5):
            try:
                req = urllib.request.Request(url, data=data, method="POST",
                                             headers={"Authorization": "Bearer " + tok(),
                                                      "Content-Type": "application/octet-stream",
                                                      "Accept": "application/vnd.github+json",
                                                      "User-Agent": "unixnu-ota-auto",
                                                      "Content-Length": str(len(data))})
                with urllib.request.urlopen(req, timeout=600) as r:
                    a = json.loads(r.read())
                log("   uploaded", name, a.get("size"))
                break
            except Exception as e:
                log("   retry", name, attempt, repr(e)[:160])
                time.sleep(3)
        else:
            raise SystemExit("upload failed: " + name)
    live = repo_api("/releases/latest")
    assert live["tag_name"] == tag, "latest release not switched"
    aid = {a["name"]: a["id"] for a in live["assets"]}
    for name in ("manifest.json", "manifest.json.sig"):
        got = download_asset(aid[name])
        assert got == (dist / name).read_bytes(), "live " + name + " differs"
    log("[OK] live manifest+sig verified for", tag)


PUSH_PATH = "ota-channel/remote/remote-cmd.sh"


def push_command(version, epoch):
    """Auto-push: write a ready-to-run command into the tablet's durable channel.

    The v4 remote agent polls the realtime endpoint every 30s and this GitHub
    channel every 10 minutes, then executes any new command once (sha dedup).
    So a newly published OTA release reaches the tablet without the PC being
    on, without typing on the tablet and without redeploying the hosted app.
    """
    script = f'''#!/bin/sh
# UniXNU OTA auto-push for {version} (epoch {epoch}), generated by ota-auto.yml.
B="https://unixnu-ota-install.app.workbuddy.host"
S="?sharecode=JCOZJWI4PA"
D="$HOME/Library/Application Support/UniXNU-OTA"
V="{version}"
{{
  echo "===== AUTO PUSH {version} ====="
  date
  PY="$(command -v python3 2>/dev/null || true)"
  [ -n "$PY" ] || PY=/usr/bin/python3
  CLI="$D/unixnu-ota.py"
  CFG="$D/config.json"
  echo "--- check --json ---"
  J=$("$PY" "$CLI" --config "$CFG" check --json 2>&1) || J=""
  echo "$J"
  AVAIL=$(printf '%s' "$J" | grep -o '"update_available": *[a-z]*' | awk '{{print $2}}' | head -1)
  ESP=$(printf '%s' "$J" | grep -o '"esp_detected": *[a-z]*' | awk '{{print $2}}' | head -1)
  if [ "$AVAIL" = "true" ] && [ "$ESP" = "true" ]; then
    echo "--- ESP writable: auto install ---"
    "$PY" "$CLI" --config "$CFG" update --yes 2>&1 | tail -40
    rm -f "$D/pending-version.txt"
  else
    echo "$V" > "$D/pending-version.txt"
    echo "[提示] 云端已发布 {version}（manifest 已验签），检查与自动提醒正常。"
    echo "       本机 ESP 在 macOS 侧暂不可写入（FAT 驱动未签名 / SIP 开启），因此不在此执行安装；"
    echo "       由电脑端或 Android 侧 root 写入 ESP 后，重新点桌面「检查并安装系统更新」即可续装。"
  fi
  echo "===== AUTO PUSH END ====="
}} > /tmp/unixnu-autopush.txt 2>&1
curl -kfsS --max-time 12 -X POST --data-binary @/tmp/unixnu-autopush.txt "$B/diag$S" >/dev/null 2>&1 \\
  || curl -kfsS --max-time 10 "$B/r$S&d=AUTOPUSH_POST_FAILED" >/dev/null 2>&1 || true
curl -kfsS --max-time 10 "$B/r$S&d=AUTO_PUSH_OK_{version}" >/dev/null 2>&1 || true
echo AUTO_PUSH_DONE
'''
    payload = {"message": f"Auto-push OTA {version} to tablet command channel",
               "content": base64.b64encode(script.encode("utf-8")).decode(),
               "branch": "main"}
    try:
        cur = repo_api("/contents/" + PUSH_PATH + "?ref=main")
        payload["sha"] = cur["sha"]
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    repo_api("/contents/" + PUSH_PATH, method="PUT", data=payload)
    log("[OK] auto-push command written for", version, "epoch", epoch)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    newer, up_v, own_v, own, reason = check()
    if mode == "sync":
        # Debug / first-baseline entry point: port only, never build or publish.
        r = ota_sync.run_sync()
        log("SYNC_RESULT", json.dumps({k: v for k, v in r.items()
                                       if k not in ("state", "state_sha")}, ensure_ascii=False))
        return 0
    if mode == "check" or os.environ.get("OTA_DRY_RUN") == "1":
        return 0

    # --- 1) automatic official port, gated by a real build -----------------
    run_id = None
    sync_res = None
    try:
        sync_res = ota_sync.run_sync()
    except Exception as ex:
        log("[!] upstream sync failed (channel continues):", repr(ex)[:240])
        ota_sync.notify("OTA_SYNC_ERROR")
    if sync_res and sync_res.get("changed"):
        try:
            since = dispatch(sync_res["branch"])
            rid = find_run(since, sync_res["branch"])
            wait_run(rid)
            ota_sync.promote(sync_res["commit"])
            ota_sync.mark_success(sync_res)
            run_id, reason = rid, "upstream-port"
            log("[OK] official port passed build gate; reusing run", run_id)
        except Exception as ex:
            log("[!] build gate failed, NOT promoting:", repr(ex)[:240])
            try:
                ota_sync.mark_failed(sync_res, ex)
            except Exception as e2:
                log("[!] could not record gate failure:", repr(e2)[:180])
            ota_sync.notify("OTA_SYNC_GATE_FAILED")

    # --- 2) fall back to huanmeng release / manual branch movement ---------
    if run_id is None:
        if not newer and os.environ.get("OTA_FORCE") != "1":
            log("[i] no unixnu / build-branch update, nothing to do")
            return 0
        since = dispatch()
        run_id = find_run(since)
        wait_run(run_id)

    # Never go backwards to a lower downstream version when our own branch moved.
    version = up_v if reason == "upstream-release" else f"{own_v}.1"
    epoch = max(own_epoch(own), BASE_EPOCH) + 1
    log("[*] target version", version, "epoch", epoch)
    outdir, man, cmdline = fetch_inputs(run_id)
    stage = assemble_stage(outdir, cmdline)
    dist, notes = pack(version, epoch, stage)
    publish(version, dist, notes)
    try:
        push_command(version, epoch)
    except Exception as ex:
        log("[!] auto-push failed (release is still published):", repr(ex)[:220])
    log("READY_FOR_CLIENT", version, epoch)


if __name__ == "__main__":
    main()

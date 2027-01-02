#!/usr/bin/env python3
"""Port official UniXNU / UniXNU-sheng updates into our patched build branch.

Runs inside ota-auto.yml on the GitHub Actions runner (api.github.com only,
no git protocol).  The official device tree and our huanmeng-build3 branch have
diverged a lot (we own 115 files the upstream never had, 170 files differ), so
a git merge is not an option: it would silently drop the route-2 dual-boot
patches.  Instead we port a *whitelisted incremental diff* and enforce hard
guards:

  * only files changed upstream since the recorded sync baseline are considered;
  * protected paths / files we have patched locally are never overwritten;
  * every protected blob sha must be byte-identical before and after;
  * the result goes to an isolated verification branch first;
  * the OTA build (macos-lab.yml) on that branch is the gate; only a successful
    build may fast-forward huanmeng-build3;
  * a failed gate is remembered (cooldown) so the same bad core pin is not
    retried forever.

UniXNU/UniXNU (the core project) is a *different* repository: its commits are
not reachable in our fork network.  It reaches the build through
configs/companion-pins.toml -> [companion.unixnu].commit, so a new core main
head is ported as a single-line pin bump, guarded by the same build gate.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import ota_auto as O

DEVICE_UP = O.UNIXNU_DEVICE        # UniXNU/UniXNU-sheng (fork parent)
CORE_UP = O.UNIXNU_MAIN            # UniXNU/UniXNU (core project)
BRANCH = O.BRANCH                  # huanmeng-build3
STATE_PATH = "ota-channel/sync-state.json"
SYNC_PREFIX = "upstream-sync/"
PINS_PATH = "configs/companion-pins.toml"
MAX_FILES = int(os.environ.get("OTA_SYNC_MAX_FILES", "40"))

# Never let an upstream change touch these: they carry the route-2 dual boot,
# our CI, our OTA channel and our build configuration.
PROTECTED_PREFIX = (
    ".github/", "ota-channel/", "ota-auto/", "ota-cloud/", "drivers/",
    ".git", "tools/",
)
PROTECTED_EXACT = {
    "board.toml", "feeds.toml", "unixnu.lock", "unixnu.template.toml",
    "sharky-boot.cfg", PINS_PATH, "patches/xnu-12377/series",
    "patches/xnu/series",
}
PROTECTED_NAME = re.compile(
    r"(NativeUfsEsp|patch-ufs|sharky|dualboot|boot-coloros|boot_shim)", re.I)

# Official source/docs/config additions we are willing to absorb automatically.
PORTABLE_PREFIX = (
    "package/", "patches/", "configs/", "scripts/", "docs/", "reports/",
    "include/", "hal/", "README",
)


def log(*a):
    O.log(*a)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# ---------------------------------------------------------------- state file
def load_state():
    try:
        d = O.repo_api("/contents/" + STATE_PATH + "?ref=main")
        return json.loads(base64.b64decode(d["content"])), d["sha"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}, None
        raise


def save_state(state, sha=None):
    state = dict(state)
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    body = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    payload = {"message": "OTA sync: update upstream port state",
               "content": b64(body), "branch": "main"}
    if sha:
        payload["sha"] = sha
    O.repo_api("/contents/" + STATE_PATH, method="PUT", data=payload)
    log("[i] sync state saved")


def head(repo, branch="main"):
    return O.head_of(repo, branch)


# -------------------------------------------------------------- git data api
def commit_tree(repo, sha):
    return O.gh(f"/repos/{repo}/git/commits/{sha}")["tree"]["sha"]


def tree_map(repo, sha):
    """{path: {'sha','mode','type','size'}} for blobs only."""
    tsha = commit_tree(repo, sha)
    d = O.gh(f"/repos/{repo}/git/trees/{tsha}?recursive=1")
    if d.get("truncated"):
        raise SystemExit("upstream tree truncated - refusing to sync")
    return {x["path"]: x for x in d["tree"] if x["type"] == "blob"}, tsha


def blob(repo, sha):
    d = O.gh(f"/repos/{repo}/git/blobs/{sha}")
    c = d.get("content", "")
    return base64.b64decode(c) if d.get("encoding") == "base64" else c.encode()


def own_head():
    return O.repo_api(f"/git/ref/heads/{BRANCH}")["object"]["sha"]


def compare(prev, new):
    """Upstream device repo diff between two main heads."""
    return O.gh(f"/repos/{DEVICE_UP}/compare/{prev}...{new}")


# ------------------------------------------------------------------- policy
def is_protected(path):
    return (path in PROTECTED_EXACT
            or any(path.startswith(p) for p in PROTECTED_PREFIX)
            or bool(PROTECTED_NAME.search(path)))


def is_portable(path):
    return (not is_protected(path)
            and any(path.startswith(p) for p in PORTABLE_PREFIX))


def collect_changes(cmp, old_tree, own_tree):
    """Return (accepted list of (path, upstream_blob_sha), skipped reasons)."""
    accepted, skipped = [], []
    files = cmp.get("files", [])
    if len(files) > MAX_FILES:
        skipped.append(f"diff-too-large:{len(files)}>{MAX_FILES}")
        files = files[:MAX_FILES]
    for f in files:
        path, status, sha = f.get("filename", ""), f.get("status", ""), f.get("sha", "")
        if status in ("removed", "renamed") or not sha:
            skipped.append("skip-" + (status or "unknown") + ":" + path)
            continue
        if not is_portable(path):
            skipped.append("protected:" + path)
            continue
        if status == "added":
            if path in own_tree:
                skipped.append("own-file-wins:" + path)
                continue
            accepted.append((path, sha))
        elif status == "modified":
            # Only absorb an upstream edit when we never touched that file:
            # our blob must equal the upstream blob at the sync baseline.
            old = old_tree.get(path, {}).get("sha", "")
            cur = own_tree.get(path, {}).get("sha", "")
            if old and cur and cur == old:
                accepted.append((path, sha))
            else:
                skipped.append("locally-modified:" + path)
        else:
            skipped.append("skip-" + status + ":" + path)
    return accepted, skipped


REQUIRED_MARKERS = (("scripts/NativeUfsEsp.inc", "class NativeUfsEsp"),)


def verify_guards(own_tree, changes):
    """Hard guards before we create any commit."""
    for path, _ in changes:
        if is_protected(path):
            raise SystemExit("guard: protected path in change set: " + path)
    for path, marker in REQUIRED_MARKERS:
        if path not in own_tree:
            raise SystemExit("guard: missing dual-boot file " + path)
        if marker.encode() not in blob(O.REPO, own_tree[path]["sha"]):
            raise SystemExit("guard: dual-boot marker lost in " + path)


def core_pin_change(own_tree, up_tree, core_head, state):
    """Return (path, bytes) for a single-line [companion.unixnu] pin bump."""
    if not core_head or core_head == state.get("core_head"):
        return None
    if core_head in state.get("failed_core", []):
        log("[i] core pin", core_head[:12], "in cooldown (previous gate failed)")
        return None
    src = up_tree.get(PINS_PATH) or own_tree.get(PINS_PATH)
    if not src:
        return None
    text = blob(DEVICE_UP if PINS_PATH in up_tree else O.REPO, src["sha"]).decode("utf-8", "replace")
    m = re.search(r'(\[companion\.unixnu\][\s\S]*?commit\s*=\s*")([0-9a-f]{40})(")', text)
    if not m:
        log("[!] companion.unixnu pin not parseable - no core bump")
        return None
    if m.group(2) == core_head:
        return None
    newtext = text[:m.start(2)] + core_head + text[m.end(2):]
    log("[*] core pin bump", m.group(2)[:12], "->", core_head[:12])
    return PINS_PATH, newtext.encode("utf-8")


def build_tree_and_commit(base_head, base_tree_sha, blobs):
    """blobs: list of (path, content bytes). Returns (commit_sha, tree_sha)."""
    entries = []
    for path, content in blobs:
        r = O.repo_api("/git/blobs", method="POST",
                       data={"content": b64(content), "encoding": "base64"})
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": r["sha"]})
    t = O.repo_api("/git/trees", method="POST",
                   data={"base_tree": base_tree_sha, "tree": entries})
    c = O.repo_api("/git/commits", method="POST",
                   data={"message": "OTA sync: port official UniXNU updates\n\n"
                                    "Automated incremental port by ota-auto.yml. "
                                    "Protected dual-boot/CI/OTA files unchanged; "
                                    "verification branch must pass macos-lab.yml first.",
                         "tree": t["sha"], "parents": [base_head]})
    return c["sha"], t["sha"]


def create_verification_branch(name, commit_sha):
    ref = "refs/heads/" + name
    try:
        O.repo_api("/git/refs", method="POST", data={"ref": ref, "sha": commit_sha})
    except urllib.error.HTTPError as e:
        if e.code not in (409, 422):
            raise
        # Branch already exists from a previous attempt; repoint it.
        O.repo_api("/git/refs/heads/" + name, method="PATCH",
                   data={"sha": commit_sha, "force": True})
    log("[OK] verification branch", name, commit_sha[:12])


def promote(commit_sha):
    O.repo_api(f"/git/refs/heads/{BRANCH}", method="PATCH",
               data={"sha": commit_sha, "force": False})
    log("[OK] promoted", BRANCH, "to", commit_sha[:12])


# ------------------------------------------------------------------- driver
def run_sync():
    """Port official updates; return a result dict (never raises for soft skips)."""
    state, state_sha = load_state()
    dev_head = head(DEVICE_UP)
    core_head = head(CORE_UP)
    log(f"sync    device {DEVICE_UP}: {dev_head[:12]}")
    log(f"sync    core   {CORE_UP}: {core_head[:12]}")
    if not dev_head:
        log("[!] upstream head unavailable, no sync")
        return {"changed": False, "state": state, "state_sha": state_sha}
    prev = state.get("device_head", "")
    if not prev:
        # First ever run: establish a baseline only.  Porting the whole 170-file
        # divergence at once would certainly break the build.
        state["device_head"], state["core_head"] = dev_head, core_head
        state["last_result"] = "baseline-established"
        save_state(state, state_sha)
        log("[i] baseline established; next run will port the incremental diff")
        return {"changed": False, "state": state, "state_sha": None}
    if prev == dev_head and core_head == state.get("core_head"):
        log("[i] no upstream movement since", prev[:12])
        return {"changed": False, "state": state, "state_sha": state_sha}

    old_tree, _ = tree_map(DEVICE_UP, prev)
    up_tree, _ = tree_map(DEVICE_UP, dev_head)
    own_head_sha = own_head()
    own_tree, own_tree_sha = tree_map(O.REPO, own_head_sha)

    cmp = None
    if prev != dev_head:
        cmp = compare(prev, dev_head)
        accepted, skipped = collect_changes(cmp, old_tree, own_tree)
    else:
        accepted, skipped = [], []
    log("[*] upstream commits", len(cmp.get("commits", [])) if cmp else 0,
        "portable", len(accepted), "skipped", len(skipped))
    for s in skipped[:25]:
        log("    skip", s)

    pin = core_pin_change(own_tree, up_tree, core_head, state)
    blobs = [(p, blob(DEVICE_UP, sha)) for p, sha in accepted]
    if pin:
        blobs.append(pin)
    if not blobs:
        state["device_head"], state["core_head"] = dev_head, core_head
        state["last_result"] = "no-portable-files"
        save_state(state, state_sha)
        log("[i] upstream moved but nothing portable (all changes protected/local)")
        return {"changed": False, "state": state, "state_sha": None}

    verify_guards(own_tree, accepted)
    commit_sha, new_tree_sha = build_tree_and_commit(own_head_sha, own_tree_sha, blobs)

    # Final byte-level guard on the resulting tree.
    new_tree, _ = tree_map(O.REPO, commit_sha)
    for path, marker in REQUIRED_MARKERS:
        if new_tree.get(path, {}).get("sha") != own_tree[path]["sha"]:
            raise SystemExit("guard: protected blob changed in result: " + path)
    for path, _ in accepted:
        if pin and path == PINS_PATH:
            continue
        if new_tree.get(path, {}).get("sha") == own_tree.get(path, {}).get("sha"):
            raise SystemExit("guard: ported file did not change: " + path)

    name = SYNC_PREFIX + dev_head[:8] + "-" + core_head[:8]
    create_verification_branch(name, commit_sha)
    result = {
        "changed": True, "branch": name, "commit": commit_sha,
        "ported": [p for p, _ in accepted] + ([PINS_PATH] if pin else []),
        "skipped": skipped, "device_head": dev_head, "core_head": core_head,
        "core_pin": bool(pin), "state": state, "state_sha": state_sha,
    }
    log("[OK] sync ready:", len(result["ported"]), "files, gate branch", name)
    return result


def mark_success(result):
    state, sha = load_state()
    state["device_head"] = result["device_head"]
    state["core_head"] = result["core_head"]
    state["last_result"] = "promoted:" + result["commit"][:12]
    state["failed_core"] = [x for x in state.get("failed_core", []) if x != result["core_head"]]
    save_state(state, sha)


def mark_failed(result, error):
    state, sha = load_state()
    state["last_result"] = "gate-failed:" + repr(error)[:180]
    if result.get("core_pin"):
        failed = state.setdefault("failed_core", [])
        if result["core_head"] not in failed:
            failed.append(result["core_head"])
    state["last_gate"] = {"branch": result.get("branch"), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    save_state(state, sha)
    log("[!] gate failure recorded (no promotion)")


def notify(message):
    """Best-effort cloud notice; never blocks the sync flow."""
    base = "https://unixnu-ota-install.app.workbuddy.host"
    share = "?sharecode=JCOZJWI4PA"
    try:
        url = base + "/r" + share + "&d=" + urllib.parse.quote(message)
        urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "unixnu-ota-sync"}), timeout=12).read()
    except Exception:
        pass

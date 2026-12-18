"""Install, update and roll back the oss package. Layout under OSS_HOME:

    versions/<v>/venv      uv-managed Python plus the wheel (immutable once verified)
    bin/oss, bin/oss-shim, marketplace   stable symlinks; every harness config names only these
    state.json             {"current": v, "previous": [v, ...]}; pin file `pin` freezes updates

Update = verify, install beside the old version, flip symlinks, run doctor, flip back on any regression."""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path

from . import __version__, paths

PY = "3.13"
KEEP = 3
ATTESTED_REPOS = frozenset({"dwinter3/oss-client"})


class UsageError(Exception):
    pass


def _vdir(v):
    return paths.home() / "versions" / v


def _state():
    return paths.read_json(paths.home() / "state.json", {"current": None, "previous": []}) or {"current": None, "previous": []}


def _save_state(st):
    from .files import atomic_write
    atomic_write(paths.home() / "state.json", json.dumps(st, indent=2) + "\n", 0o600)


def wheel_version(wheel):
    m = re.match(r"oss_client-([0-9][^-]*)-", Path(wheel).name)
    if not m or not Path(wheel).is_file():
        raise UsageError(f"oss: {wheel} does not look like an oss_client wheel")
    return m.group(1)


def _wheel_name_version(name):
    """The version in a release asset's file name; the wheel is not downloaded in --dry-run, so no file check (main's
    wheel_version() now also requires the file to exist)."""
    m = re.match(r"oss_client-([0-9][^-]*)-", name)
    if not m:
        raise UsageError(f"oss: {name} does not look like an oss_client wheel")
    return m.group(1)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _flip(link, target):
    link = Path(link)
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(f".{link.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    os.replace(tmp, link)


def activate(v):
    root = _vdir(v)
    venv = root / "venv"
    sp = next((venv / "lib").glob("python*/site-packages"))
    _flip(paths.home() / "bin" / "oss", venv / "bin" / "oss")
    _flip(paths.home() / "bin" / "oss-shim", venv / "bin" / "oss-shim")
    _flip(paths.home() / "marketplace", sp / "oss" / "marketplace")


def install_wheel(wheel, version):
    root = _vdir(version)
    if (root / ".complete").exists():
        return root
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("oss: uv is required (https://docs.astral.sh/uv/); install it, then retry")
    shutil.rmtree(root, ignore_errors=True)   # a half-built earlier attempt has no .complete marker
    root.mkdir(parents=True, mode=0o700)
    # Built in place: a venv records its own absolute path, so it must never be moved after creation.
    for argv in ([uv, "--managed-python", "venv", "--python", PY, str(root / "venv")],
                 [uv, "pip", "install", "--python", str(root / "venv" / "bin" / "python"), str(wheel)]):   # with dependencies (cryptography, for push/pull)
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode:
            shutil.rmtree(root, ignore_errors=True)
            raise SystemExit(f"oss: install step failed: {' '.join(argv[:4])}: {(r.stderr or r.stdout)[-300:]}")
    (root / ".complete").write_text(version + "\n")
    return root


def _health(agents):
    """Agents that are green now: name -> True. Used to detect a regression after a flip."""
    from .cli import doctor_checks
    return {n: not any(ok is False for _, ok, _ in doctor_checks(n)) for n in agents}


def _agents():
    root = paths.home() / "agents"
    return sorted(p.name for p in root.iterdir() if (p / "agent.json").is_file()) if root.is_dir() else []


def _smoke():
    r = subprocess.run([str(paths.home() / "bin" / "oss"), "--version"], capture_output=True, text=True, timeout=30)
    s = subprocess.run([str(paths.home() / "bin" / "oss-shim")], capture_output=True, text=True, timeout=30,
                       env=dict(os.environ, OSS_AGENT="", OSS_SHIM_NO_INFER="1"))   # exits 2 with a message, proving the entry point imports
    return r.returncode == 0 and "oss " in r.stdout and s.returncode == 2


def switch(version, wheel=None):
    st = _state()
    before = _health(_agents())
    old = st.get("current")
    if old == version:
        print(f"oss {version} is already current")
        return 0
    activate(version)
    ok = _smoke()
    after = _health(_agents()) if ok else {}
    regress = [n for n, g in before.items() if g and not after.get(n, False)]
    if not ok or regress:
        if old:
            activate(old)
        print(f"oss: {version} failed ({'smoke test' if not ok else 'regressed: ' + ', '.join(regress)}); rolled back to {old}",
              file=sys.stderr)
        return 1
    prev = [v for v in ([old] if old else []) + st.get("previous", []) if v and v != version]
    st = {"current": version, "previous": prev[:KEEP]}
    _save_state(st)
    for gone in [d.name for d in (paths.home() / "versions").iterdir() if not d.name.startswith(".")]:
        if gone != version and gone not in st["previous"]:
            shutil.rmtree(_vdir(gone), ignore_errors=True)
    print(f"oss {old or 'none'} -> {version}; {len(before)} agent(s) healthy")
    return 0


def self_install(a):
    v = wheel_version(a.wheel)
    paths.home().mkdir(parents=True, mode=0o700, exist_ok=True)
    install_wheel(a.wheel, v)
    activate(v)
    if not _smoke():
        print("oss: smoke test failed after install", file=sys.stderr)
        return 1
    _save_state({"current": v, "previous": _state().get("previous", [])})
    print(f"oss {v} installed. Add {paths.home() / 'bin'} to PATH (or call it by full path).")
    return 0


def _download(repo, tag, dest):
    gh = shutil.which("gh")
    if not gh:
        raise SystemExit("oss: gh is required to fetch a release; or pass --from <wheel>")
    argv = [gh, "release", "download", *([_norm_tag(tag)] if tag else []), "--repo", repo, "--dir", str(dest),
            "--pattern", "oss_client-*.whl", "--pattern", "SHA256SUMS"]
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"oss: release download failed: {r.stderr.strip()[-200:]}")
    wheels = list(Path(dest).glob("oss_client-*.whl"))
    if len(wheels) != 1:
        raise SystemExit("oss: release has no single wheel asset")
    sums = Path(dest) / "SHA256SUMS"
    if not sums.is_file():
        raise SystemExit("oss: release has no SHA256SUMS; refusing an unchecked artifact")
    want = {ln.split()[1].lstrip("*"): ln.split()[0] for ln in sums.read_text().splitlines() if len(ln.split()) == 2}
    if want.get(wheels[0].name) != sha256(wheels[0]):
        raise SystemExit("oss: sha256 mismatch for the release wheel; not installing")
    gh = shutil.which("gh")
    if not gh:
        print("gh not found; skipping attestation check (sha256 verified). Install gh to verify provenance", file=sys.stderr)
        return wheels[0]
    r = subprocess.run([gh, "attestation", "verify", str(wheels[0]), "--repo", repo], capture_output=True, text=True)
    if r.returncode == 0:
        print("attestation: verified")
    elif repo.casefold() in ATTESTED_REPOS:
        raise SystemExit(f"attestation verification failed for {repo}; not installing")
    else:
        print(f"attestation: not verifiable for {repo} (sha256 verified); continuing without provenance", file=sys.stderr)
    return wheels[0]


# --------------------------------------------------------------------------- update --check / --dry-run (read-only)
# Exit codes of `oss update --check`: 0 up to date (or ahead of the latest release), 1 an update is available,
# 2 the answer could not be determined (no gh, offline, release not found). Neither mode writes anything: no OSS_HOME
# directory is created, nothing is downloaded, installed or flipped, and the pin is untouched.
CHECK_UP_TO_DATE, CHECK_UPDATE_AVAILABLE, CHECK_UNKNOWN = 0, 1, 2


class ReleaseLookupError(Exception):
    pass


def _norm_tag(tag):
    """Release tags are v-prefixed; `--tag 0.1.3` means v0.1.3 (used by the real update and by the preview alike)."""
    return f"v{tag}" if tag and re.fullmatch(r"[0-9]+(\.[0-9]+)*", tag) else tag


def _vkey(v):
    return tuple(int(x) for x in re.findall(r"[0-9]+", v or ""))


def _release_info(repo, tag=None):
    """Metadata of a GitHub release (the latest one when tag is None) via `gh release view`; nothing is downloaded.
    Returns {"tag": "v0.1.4", "version": "0.1.4", "assets": [names]}. Raises ReleaseLookupError."""
    gh = shutil.which("gh")
    if not gh:
        raise ReleaseLookupError("gh is not installed, so the release list cannot be read")
    argv = [gh, "release", "view", *([_norm_tag(tag)] if tag else []), "--repo", repo, "--json", "tagName,assets"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReleaseLookupError(f"gh release view failed: {type(e).__name__}") from e
    if r.returncode:
        raise ReleaseLookupError(f"release {_norm_tag(tag) or '(latest)'} not found in {repo}: {r.stderr.strip()[-160:] or 'gh failed'}")
    try:
        d = json.loads(r.stdout)
        return {"tag": d["tagName"], "version": d["tagName"].lstrip("v"), "assets": [a["name"] for a in d.get("assets", [])]}
    except (ValueError, KeyError, TypeError) as e:
        raise ReleaseLookupError("gh returned an unreadable release") from e


def _stable_version():
    """What the stable symlinks (bin/oss) point at right now, else state.json's current, else None. Read-only."""
    try:
        m = re.search(r"/versions/([^/]+)/", os.path.realpath(paths.home() / "bin" / "oss") + "/")
        if m and (paths.home() / "bin" / "oss").is_symlink():
            return m.group(1)
    except OSError:
        pass
    return _state().get("current")


def _compare(have, want):
    """'same', 'newer' (want is newer than have), 'older' (want is a downgrade), or 'unknown'."""
    if not have or not want:
        return "unknown"
    if have == want:
        return "same"
    a, b = _vkey(have), _vkey(want)
    if not a or not b:
        return "unknown"
    return "newer" if b > a else "older" if b < a else "same"


def _pin():
    f = paths.home() / "pin"
    return f.read_text().strip() if f.exists() else None


def check(a):
    st = _state()
    stable = _stable_version()
    pin = _pin()
    print("oss update --check (read-only)")
    print(f"  installed (this oss): {__version__}")
    print(f"  stable (active symlinks): {stable or 'none (not installed with `oss self-install`)'}")
    if st.get("previous"):
        print(f"  previous (for --rollback): {', '.join(st['previous'])}")
    print(f"  pinned: {pin or 'no'}")
    try:
        rel = _release_info(a.repo, a.tag)
    except ReleaseLookupError as e:
        print(f"  latest release: unknown ({e})", file=sys.stderr)
        print("  status: could not check (exit 2)")
        return CHECK_UNKNOWN
    print(f"  {'release ' + rel['tag'] if a.tag else 'latest release'} ({a.repo}): {rel['tag']}")
    rel_cmp = _compare(stable or __version__, rel["version"])
    if rel_cmp == "newer":
        extra = f" (pinned to {pin}: `oss update` will not apply it until `oss update --unpin`)" if pin and not a.tag else ""
        print(f"  status: UPDATE AVAILABLE {stable or __version__} -> {rel['version']}{extra} (exit 1)")
        return CHECK_UPDATE_AVAILABLE
    if rel_cmp == "older":
        print(f"  status: up to date; stable {stable or __version__} is ahead of the release {rel['version']} (exit 0)")
        return CHECK_UP_TO_DATE
    if rel_cmp == "same":
        print("  status: up to date (exit 0)")
        return CHECK_UP_TO_DATE
    print("  status: could not compare the versions (exit 2)")
    return CHECK_UNKNOWN


def dry_run(a):
    home = paths.home()
    st = _state()
    stable = _stable_version()
    print("oss update --dry-run (nothing is downloaded, installed or changed)")
    if a.rollback:
        if not st.get("previous"):
            print("  rollback: nothing to roll back to")
            return 1
        print(f"  would flip the stable symlinks {st.get('current')} -> {st['previous'][0]} and run the smoke test; "
              f"{st.get('current')} becomes the rollback target")
        return 0
    pin = _pin()
    if pin and not a.source and not a.tag:
        print(f"  pinned to {pin}: `oss update` would do nothing (`oss update --unpin` to follow releases)")
        return 0
    steps = []
    if a.source:
        wheel = Path(a.source)
        if not wheel.is_file():
            print(f"oss: --from {a.source}: no such file", file=sys.stderr)
            return 1
        v = wheel_version(wheel)
        steps.append(f"use the local wheel {wheel} (sha256 {sha256(wheel)}); a local wheel has no SHA256SUMS to check against")
    else:
        try:
            rel = _release_info(a.repo, a.tag)
        except ReleaseLookupError as e:
            print(f"oss: {e}", file=sys.stderr)
            return 1
        v = rel["version"]
        wheels = [n for n in rel["assets"] if re.fullmatch(r"oss_client-.+\.whl", n)]
        if len(wheels) != 1 or "SHA256SUMS" not in rel["assets"]:
            print(f"oss: release {rel['tag']} would be refused: needs exactly one oss_client-*.whl and a SHA256SUMS "
                  f"(has {', '.join(rel['assets']) or 'no assets'})", file=sys.stderr)
            return 1
        steps.append(f"download {wheels[0]} and SHA256SUMS from {a.repo} release {rel['tag']} (nothing is downloaded now)")
        steps.append("verify: the wheel's sha256 must equal its SHA256SUMS entry, else refuse; then `gh attestation verify "
                     f"--repo {a.repo}` (reported, sha256 still enforced)")
        if _wheel_name_version(wheels[0]) != v:
            print(f"oss: release tag {rel['tag']} carries wheel {wheels[0]}; the wheel version is what would be installed", file=sys.stderr)
            v = _wheel_name_version(wheels[0])
    rel_cmp = _compare(stable, v)
    if rel_cmp == "same":
        print(f"  oss {v} is already the stable version: update would change nothing")
        return 0
    if rel_cmp == "older":
        print(f"  WARNING: this is a DOWNGRADE, stable {stable} -> {v}")
    done = (_vdir(v) / ".complete").exists()
    uv = shutil.which("uv")
    steps.append(f"install beside the current version in {_vdir(v) / 'venv'} with uv (Python {PY})" if not done else
                 f"reuse the already-built {_vdir(v) / 'venv'}")
    if not done and not uv:
        steps[-1] += "  [uv is NOT installed: update would stop here]"
    steps.append(f"flip the stable symlinks {home / 'bin' / 'oss'}, {home / 'bin' / 'oss-shim'} and {home / 'marketplace'} "
                 f"({stable or 'none'} -> {v})")
    steps.append(f"run the smoke test and `oss doctor` for {len(_agents())} agent(s); roll back to {stable or 'none'} on any regression")
    keep = ([stable] if stable else []) + [x for x in st.get("previous", []) if x != v]
    gone = sorted(d.name for d in (home / "versions").iterdir() if not d.name.startswith(".") and d.name not in [v, *keep[:KEEP + 1]]) \
        if (home / "versions").is_dir() else []
    steps.append("remove old versions: " + (", ".join(gone) if gone else "none"))
    print(f"  {'upgrade' if rel_cmp == 'newer' else 'change'}: {stable or 'none'} -> {v}")
    for i, s in enumerate(steps, 1):
        print(f"  {i}. would {s}")
    return 0


def preview(a):
    """Entry for --check and --dry-run: refuses to combine them with the commands that write."""
    if a.pin or a.unpin or (a.check and a.rollback):
        print("oss: --check and --dry-run are read-only and cannot be combined with --pin, --unpin or (--check) --rollback",
              file=sys.stderr)
        return 2
    return check(a) if a.check else dry_run(a)


def update(a):
    if getattr(a, "check", False) or getattr(a, "dry_run", False):
        return preview(a)
    home = paths.home()
    if a.pin:
        (home).mkdir(parents=True, exist_ok=True)
        (home / "pin").write_text(a.pin + "\n")
        print(f"pinned to {a.pin}")
        return 0
    if a.unpin:
        (home / "pin").unlink(missing_ok=True)
        print("unpinned")
        return 0
    st = _state()
    if a.rollback:
        if not st.get("previous"):
            print("oss: nothing to roll back to", file=sys.stderr)
            return 1
        target = st["previous"][0]
        cur = st["current"]
        activate(target)
        if not _smoke():
            activate(cur)
            print("oss: rollback target failed its smoke test; staying on current", file=sys.stderr)
            return 1
        _save_state({"current": target, "previous": [cur] + st["previous"][1:]})
        print(f"oss rolled back {cur} -> {target}")
        return 0
    pin = (home / "pin").read_text().strip() if (home / "pin").exists() else None
    if pin and not a.source and not a.tag:
        print(f"oss: pinned to {pin}; `oss update --unpin` to follow releases")
        return 0
    with tempfile.TemporaryDirectory() as td:
        wheel = Path(a.source) if a.source else _download(a.repo, a.tag, td)
        v = wheel_version(wheel)
        install_wheel(wheel, v)
        return switch(v)

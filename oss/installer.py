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
# REL-PIPE-01: releases are signed (cosign, KMS key) over SHA256SUMS, which lists the wheel's digest. The matching public key ships inside the
# client, so a client verifies the next release with a key it already trusts. No key file, no verified release (fail closed).
RELEASE_KEY = Path(__file__).with_name("release_key.pub")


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


def _parse_sums(text):
    """{filename: sha256} from a SHA256SUMS file. Any line that is not `<64 hex>  <name>`, or a name listed twice, rejects the whole file."""
    out = {}
    for ln in text.splitlines():
        m = re.fullmatch(r"([0-9a-f]{64}) [ *]([^/\\\s][^/\\]*)", ln)
        if not m or m.group(2) in out:
            raise SystemExit("oss: SHA256SUMS is malformed; not installing")
        out[m.group(2)] = m.group(1)
    return out


def _verify_signature(sums, sig):
    """cosign verify-blob of SHA256SUMS against the public key built into this client. Fails closed on everything."""
    key = RELEASE_KEY
    try:
        has_key = key.is_file() and "BEGIN PUBLIC KEY" in key.read_text()
    except OSError:
        has_key = False
    if not has_key:
        raise SystemExit("oss: this client has no release public key; refusing a release it cannot verify (or pass --from <wheel>)")
    cosign = shutil.which("cosign")
    if not cosign:
        raise SystemExit("oss: cosign is required to verify a release (https://docs.sigstore.dev/cosign/); or pass --from <wheel>")
    try:
        r = subprocess.run([cosign, "verify-blob", "--key", str(key), "--signature", str(sig), "--insecure-ignore-tlog=true", str(sums)],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("oss: cosign could not run; refusing an unverified release") from None
    if r.returncode != 0:
        raise SystemExit("oss: the release signature does not verify against this client's release key "
                         "(a bad or forged signature, the wrong key, or a changed SHA256SUMS); not installing")


def _download(repo, tag, dest):
    gh = shutil.which("gh")
    if not gh:
        raise SystemExit("oss: gh is required to fetch a release; or pass --from <wheel>")
    argv = [gh, "release", "download", *([tag] if tag else []), "--repo", repo, "--dir", str(dest),
            "--pattern", "oss_client-*.whl", "--pattern", "SHA256SUMS", "--pattern", "SHA256SUMS.sig"]
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"oss: release download failed: {r.stderr.strip()[-200:]}")
    wheels = list(Path(dest).glob("oss_client-*.whl"))
    if len(wheels) != 1:
        raise SystemExit("oss: release has no single wheel asset")
    sums, sig = Path(dest) / "SHA256SUMS", Path(dest) / "SHA256SUMS.sig"
    if not sums.is_file():
        raise SystemExit("oss: release has no SHA256SUMS; refusing an unchecked artifact")
    if not sig.is_file():
        raise SystemExit("oss: release has no SHA256SUMS.sig; refusing an unsigned release")
    _verify_signature(sums, sig)                                   # the signature covers the digests...
    want = _parse_sums(sums.read_text()).get(wheels[0].name)       # ...and the digests cover the wheel
    if want is None or want != sha256(wheels[0]):
        raise SystemExit("oss: sha256 mismatch for the release wheel; not installing")
    print("signature: verified (cosign); sha256: matches")
    return wheels[0]


def update(a):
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

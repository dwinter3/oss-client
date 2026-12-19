"""The local at-rest key: one 256-bit AES key per OSS home, created on first use, never leaves this machine.

Where it lives: on macOS the login Keychain (generic password, service `oss-local-at-rest`, account = the OSS home path),
via the `security` CLI; everywhere else, or if the Keychain cannot be used, a 0600 file under <OSS home>/keys/ (dir 0700).
Load order is Keychain, then file; a key is created only when neither holds one, in the Keychain when that works, else the
file. OSS_LOCAL_KEY_BACKEND=file skips the Keychain (headless boxes, CI).

The stored value is "<kid>:<base64 key>". The key is read only by load()/get_or_create() on the encrypt and decrypt paths,
is held in a bytearray that is wiped after use (best effort, see crypto.py), and is never logged or printed; error
messages never contain it or the contents of the key file."""
import base64, binascii, os, subprocess, sys
from .. import paths

SERVICE = "oss-local-at-rest"
KEY_LEN = 32
FILE_NAME = "local-at-rest.key"


class LocalKeyError(ValueError):
    pass


class LocalKey:
    def __init__(self, kid, key):
        if len(key) != KEY_LEN:
            raise LocalKeyError("local key is not 32 bytes")
        self.kid, self._k = kid, bytearray(key)

    def key(self):
        if self._k is None:
            raise LocalKeyError("local key already wiped")
        return self._k

    def wipe(self):
        if self._k is not None:
            for i in range(len(self._k)):
                self._k[i] = 0
            self._k = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.wipe()

    def __repr__(self):
        return f"<LocalKey {self.kid} redacted>"


def key_file():
    return paths.home() / "keys" / FILE_NAME


def _security(args, stdin=None):
    """Run the macOS `security` CLI; returns (returncode, stdout). Tests replace this; they never touch the real Keychain."""
    try:
        r = subprocess.run(["security", *args], capture_output=True, text=True, timeout=30, input=stdin)
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return r.returncode, r.stdout


def _keychain_enabled():
    return sys.platform == "darwin" and os.environ.get("OSS_LOCAL_KEY_BACKEND", "").lower() != "file"


def _account():
    return str(paths.home())


def _parse(value):
    try:
        kid, b64 = value.strip().split(":", 1)
        raw = base64.b64decode(b64, validate=True)
    except (ValueError, binascii.Error):
        raise LocalKeyError("the stored local key is malformed") from None
    if not kid or len(raw) != KEY_LEN:
        raise LocalKeyError("the stored local key is malformed")
    try:
        return LocalKey(kid, raw)
    finally:
        del raw


def _from_keychain():
    if not _keychain_enabled():
        return None
    rc, out = _security(["find-generic-password", "-s", SERVICE, "-a", _account(), "-w"])
    return _parse(out) if rc == 0 and out.strip() else None


def _from_file():
    p = key_file()
    try:
        text = p.read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise LocalKeyError(f"cannot read the local key file {p}") from None
    if p.stat().st_mode & 0o077:
        raise LocalKeyError(f"the local key file {p} is readable by other users; run `chmod 600` on it")
    return _parse(text)


def load():
    """The existing key, or None if this OSS home has none yet. Raises LocalKeyError if one exists but is unusable."""
    return _from_keychain() or _from_file()


def _create():
    kid = "lk-" + os.urandom(4).hex()
    raw = os.urandom(KEY_LEN)
    value = f"{kid}:{base64.b64encode(raw).decode()}"
    if _keychain_enabled():
        # -U updates in place. The value is on argv for the instant `security` runs (the CLI has no stdin form); this
        # happens once, at key creation, and is visible only to processes that can already read this user's process list.
        rc, _ = _security(["add-generic-password", "-s", SERVICE, "-a", _account(), "-U", "-w", value])
        if rc == 0:
            return LocalKey(kid, raw)
    d = key_file().parent
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    fd = os.open(key_file(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(value + "\n")
    return LocalKey(kid, raw)


def get_or_create():
    """For the encrypt path: the key, created on first use."""
    return load() or _create()


def require():
    """For the decrypt path: the key, or a clear error. Never creates one (a fresh key could not open old objects)."""
    k = load()
    if k is None:
        raise LocalKeyError("this machine has no local at-rest key for these objects (OSS home "
                            f"{paths.home()}); they were encrypted elsewhere or the key was deleted, so they cannot be read here")
    return k

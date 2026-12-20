"""The local at-rest key: one 256-bit AES key per OSS home, created on first use, never leaves this machine.

Where it lives: on macOS the login Keychain (generic password, service `oss-local-at-rest`, account = the OSS home path),
via the `security` CLI; everywhere else, or if the Keychain cannot be used, a 0600 file under <OSS home>/keys/ (dir 0700).
Load order is Keychain, then file; a key is created only when neither holds one, in the Keychain when that works, else the
file. OSS_LOCAL_KEY_BACKEND=file skips the Keychain (headless boxes, CI); =keychain uses only the Keychain and ignores the file.

If BOTH a Keychain key and a key file exist (a user hit by the locked-Keychain bug that SEC-LOCALKEY-LOCKED-01 fixed may hold two different keys), load,
require and get_or_create refuse with a LocalKeyError that names both and points to docs/LOCAL-KEY-RECOVERY.md. Nothing is chosen, written, deleted or
migrated; an explicit OSS_LOCAL_KEY_BACKEND=keychain|file is the operator's way out, and it uses only that backend.

The stored value is "<kid>:<base64 key>". The key is read only by load()/get_or_create() on the encrypt and decrypt paths,
is held in a bytearray that is wiped after use (best effort, see crypto.py), and is never logged or printed; error
messages never contain it or the contents of the key file."""
import base64, binascii, errno, hmac, os, subprocess, sys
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


NOT_FOUND = 44   # `security find-generic-password` exit status for "item could not be found" (errSecItemNotFound)


NO_BINARY = 127  # `security` does not exist here (the only "could not run" case that means "no Keychain on this machine")
TIMEOUT = 124    # it ran but did not finish: a locked Keychain waits for an unlock prompt forever. An ERROR, never "absent".
UNRUNNABLE = 126  # it exists but could not be run or failed in some other unexpected way. Also an error.


def _security(args, stdin=None):
    """Run the macOS `security` CLI; returns (returncode, stdout). NO_BINARY (127) only when the binary is missing; a timeout is TIMEOUT
    (124) and any other failure to run it is UNRUNNABLE (126), so a locked or hung Keychain can never read as "no key here". Tests replace
    this; they never touch the real Keychain."""
    try:
        r = subprocess.run(["security", *args], capture_output=True, text=True, timeout=30, input=stdin)
    except FileNotFoundError:
        return NO_BINARY, ""
    except subprocess.TimeoutExpired:
        return TIMEOUT, ""
    except OSError as e:
        return (NO_BINARY if e.errno == errno.ENOENT else UNRUNNABLE), ""
    except subprocess.SubprocessError:
        return UNRUNNABLE, ""
    return r.returncode, r.stdout


def _backend():
    """The operator's explicit choice: "file", "keychain", or "" (none: both backends are read, and both holding a key is an error)."""
    v = os.environ.get("OSS_LOCAL_KEY_BACKEND", "").strip().lower()
    return v if v in ("file", "keychain") else ""


def _keychain_enabled():
    return sys.platform == "darwin" and _backend() != "file"


RECOVERY_DOC = "docs/LOCAL-KEY-RECOVERY.md"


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
    """-> (key or None, error or None). Only the not-found status means "no key here"; any other failure (locked Keychain,
    denied prompt, timeout) is an error, never "absent", so a hiccup can never lead to a second key being minted."""
    if not _keychain_enabled():
        return None, None
    rc, out = _security(["find-generic-password", "-s", SERVICE, "-a", _account(), "-w"])
    if rc == 0 and out.strip():
        return _parse(out), None
    if rc in (NOT_FOUND, NO_BINARY):    # not found, or no `security` binary at all
        return None, None
    return None, f"the macOS Keychain could not be read (security exit {rc}); unlock it, or set OSS_LOCAL_KEY_BACKEND=file to use the key file"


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


def _all():
    """Every key this machine holds for this OSS home, Keychain first -> (list, keychain error or None).
    With no explicit backend, a Keychain key AND a key file together is an error (never a silent choice)."""
    backend = _backend()
    if backend == "keychain" and not _keychain_enabled():
        raise LocalKeyError("OSS_LOCAL_KEY_BACKEND=keychain is set, but the macOS Keychain is not available on this machine")
    kc, kc_err = _from_keychain()
    if backend == "keychain":
        return [k for k in (kc,) if k], kc_err                      # the file is ignored, by the operator's choice
    try:
        f = _from_file()
    except LocalKeyError:
        if kc:
            kc.wipe()
        raise
    if kc and f and backend == "":
        same = hmac.compare_digest(bytes(kc.key()), bytes(f.key()))
        kc.wipe()
        f.wipe()
        raise LocalKeyError(
            f"two local at-rest keys exist for {paths.home()}: one in the macOS Keychain (service {SERVICE}) and one in the key file {key_file()}. "
            + ("They are byte-identical, but " if same else "They are different keys, so ")
            + "OSS will not choose between them. Nothing was changed, written or deleted. Do not delete either key yet. "
            f"Choose one explicitly with OSS_LOCAL_KEY_BACKEND=keychain or OSS_LOCAL_KEY_BACKEND=file, and read {RECOVERY_DOC} first.")
    return [k for k in (kc, f) if k], kc_err


def _wipe_all(keys, keep=None):
    for k in keys:
        if k is not keep:
            k.wipe()


def load(kid=None):
    """The key for `kid` (the preferred key, Keychain first, when kid is None), or None if there is none. Raises LocalKeyError
    if the Keychain could not be read and no other key matches."""
    keys, kc_err = _all()
    pick = next((k for k in keys if kid is None or k.kid == kid), None)
    _wipe_all(keys, pick)
    if pick is None and kc_err:
        raise LocalKeyError(kc_err)
    return pick


def _create():
    kid = "lk-" + os.urandom(4).hex()
    raw = os.urandom(KEY_LEN)
    value = f"{kid}:{base64.b64encode(raw).decode()}"
    if _keychain_enabled():
        # `security -i` takes the command on stdin, so the key is never on argv. No -U: an existing item is never
        # overwritten. Success is verified by reading it back (the interactive mode's exit status is not trusted).
        cmd = f'add-generic-password -s {SERVICE} -a "{_account().replace(chr(34), "")}" -w {value}\n'
        rc, _ = _security(["-i"], stdin=cmd)
        if rc in (TIMEOUT, UNRUNNABLE):
            # The write may still land (an unlock prompt answered later), so a file key now could become a second key. Refuse.
            raise LocalKeyError(f"the macOS Keychain did not answer (security exit {rc}); unlock it, or set OSS_LOCAL_KEY_BACKEND=file to use the key file")
        back, err = _from_keychain()
        if err:
            raise LocalKeyError(err)
        if back is not None:
            ok = back.kid == kid
            back.wipe()
            if ok:
                return LocalKey(kid, raw)
        if _backend() == "keychain":
            raise LocalKeyError("OSS_LOCAL_KEY_BACKEND=keychain is set, but the key could not be stored in the macOS Keychain; no file key was written")
    d = key_file().parent
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    fd = os.open(key_file(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(value + "\n")
    return LocalKey(kid, raw)


def get_or_create():
    """For the encrypt path: the preferred key, created on first use. Never creates while the Keychain is merely unreadable."""
    keys, kc_err = _all()
    if keys:
        _wipe_all(keys, keys[0])
        return keys[0]
    if kc_err:
        raise LocalKeyError(kc_err)
    return _create()


def require(kid=None):
    """For the decrypt path: the key for `kid`, or a clear error naming the wanted and available key ids. Never creates one
    (a fresh key could not open old objects). Key ids are not secret."""
    keys, kc_err = _all()
    pick = next((k for k in keys if kid is None or k.kid == kid), None)
    have = [k.kid for k in keys]
    _wipe_all(keys, pick)
    if pick is not None:
        return pick
    if kc_err:
        raise LocalKeyError(kc_err)
    if not have:
        raise LocalKeyError("this machine has no local at-rest key for these objects (OSS home "
                            f"{paths.home()}); they were encrypted elsewhere or the key was deleted, so they cannot be read here")
    raise LocalKeyError(f"these objects were encrypted with key {kid}, but this machine's key for {paths.home()} is {', '.join(have)}; "
                        "restore the key they were encrypted with")

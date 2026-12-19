"""One inbox-record signer, shared by the daemon (oss/bridged.py) and the readers (oss/oss_mcp.py).

The MAC bytes are the SEC-INBOX-HMAC array. Do not reorder the fields or change the separators: already-signed
inboxes verify against these exact bytes. Call sites keep their old names; this module is the only copy of the logic.

A new legacy slot is [inode, size, digest]. An old slot is [inode, size]: it still loads, and a missing digest is
never a content match, so a same-length rewrite of that prefix is not detected. The allowance holds only while
that inode is unchanged and the file has not been observed shorter than the recorded size. A shrink below the
recorded size, a shrink below the reader's cursor, or a new inode removes that role from the key file. The rewrite
is atomic, mode 0600, O_NOFOLLOW, and copies the key hex unchanged. A digest mismatch leaves the slot in place.
"""
import hashlib, hmac, json, os, re, stat, time  # noqa: E401
from pathlib import Path

INBOX_MAC_LABEL = "oss-inbox-v1"
KEY_VERSION = 1


class InboxKeyError(Exception):
    """The agent's inbox key is missing (when it must exist), unreadable, or not owner-only."""


def inbox_key_path(inbox):
    return str(Path(os.path.expanduser(str(inbox)))) + ".key"


def inbox_canon(rec):
    """Canonical bytes the MAC covers: a fixed-order JSON array, so no field can slide into another."""
    return json.dumps([INBOX_MAC_LABEL, rec.get("id"), rec.get("from"), rec.get("to"), rec.get("text"), rec.get("at"), rec.get("seq")],
                      ensure_ascii=False, separators=(",", ":")).encode()


def inbox_mac(key, rec):
    return hmac.new(key, inbox_canon(rec), hashlib.sha256).hexdigest()


def inbox_rec_ok(key, rec, expect_to=None):
    """True when rec carries a valid mac over its own fields (constant-time compare)."""
    mac = rec.get("mac")
    if not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{64}", mac):
        return False
    if not (all(isinstance(rec.get(k), str) for k in ("id", "from", "to", "text"))
            and isinstance(rec.get("at"), (int, float)) and not isinstance(rec.get("at"), bool)
            and isinstance(rec.get("seq"), int) and not isinstance(rec.get("seq"), bool)):
        return False
    if not hmac.compare_digest(mac, inbox_mac(key, rec)):
        return False
    return not (expect_to and rec["to"] and rec["to"] != expect_to)


def classify_key(path):
    """("absent"|"unreadable"|"mode"|"corrupt"|"ok", payload). Payload is the OSError type name, the key dict, or None.

    The two readers raise different sentences for the same fact; they share this classification and keep their own text.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "absent", None
    except OSError as e:
        return "unreadable", type(e).__name__
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return "mode", None
    try:
        with open(path) as fh:
            d = json.load(fh)
        key = bytes.fromhex(d["key"])
        if d.get("v") != KEY_VERSION or len(key) != 32:
            raise ValueError("shape")
        return "ok", {"key": key, "legacy": d.get("legacy") if isinstance(d.get("legacy"), dict) else {}}
    except (OSError, ValueError, KeyError, TypeError):
        return "corrupt", None


def read_inbox_key(path):
    """{"key": bytes, "legacy": {...}} or None when there is no key file. A key that exists but is not a regular owner-only
    file of this user, or does not parse, raises InboxKeyError: never treated as absent."""
    kind, payload = classify_key(path)
    if kind == "absent":
        return None
    if kind == "unreadable":
        raise InboxKeyError(f"inbox key unreadable: {payload}") from None
    if kind == "mode":
        raise InboxKeyError("inbox key is not an owner-only regular file")
    if kind == "corrupt":
        raise InboxKeyError("inbox key file is corrupt") from None
    return payload


def _pull_beside(inbox):
    """bridged.pull_path_of, inlined. No expanduser: oss_mcp.pull_path_of expands, and that function stays where it is."""
    p = str(inbox)
    return (p[:-len(".jsonl")] if p.endswith(".jsonl") else p) + ".pull.jsonl"


# Whole prefix when it is at most this long. A longer prefix is the head and tail only, so key creation
# does not read an unbounded file. Tests and real migration files sit under the whole-prefix cap.
_WHOLE = 1024 * 1024
_EDGE = 65536


def legacy_slot(path):
    """[inode, size, digest] for the bytes already in path, or None when the file is absent."""
    path = os.path.expanduser(str(path))
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_ino, st.st_size, digest_prefix(path, st.st_size)]


def digest_prefix(path, size):
    """Digest of the first `size` bytes. The whole span when it is small, else a framed head and tail."""
    size = int(size)
    with open(path, "rb") as fh:
        if size <= _WHOLE:
            return hashlib.sha256(fh.read(size)).hexdigest()
        head = fh.read(_EDGE)
        fh.seek(max(size - _EDGE, 0))
        tail = fh.read(_EDGE)
    return hashlib.sha256(b"e" + size.to_bytes(8, "big") + head + tail).hexdigest()


def drop_legacy(key_path, role):
    """Remove one role from the key file's legacy object. The key hex is copied unchanged."""
    key_path = os.path.expanduser(str(key_path))
    try:
        st = os.lstat(key_path)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return
    import fcntl
    fd = os.open(key_path, os.O_RDWR | os.O_NOFOLLOW)
    tmp = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            raw += chunk
        try:
            doc = json.loads(raw.decode())
        except (ValueError, UnicodeError):
            return
        legacy = doc.get("legacy") if isinstance(doc.get("legacy"), dict) else None
        if not legacy or role not in legacy:
            return
        key_hex = doc.get("key")
        legacy.pop(role, None)
        doc["legacy"] = legacy
        if doc.get("key") != key_hex:
            return
        body = json.dumps(doc).encode()
        tmp = f"{key_path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(out, body)
            os.fsync(out)
        finally:
            os.close(out)
        os.replace(tmp, key_path)
        tmp = None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        os.close(fd)


def note_cursor(key_path, role, saved_ino, saved_pos, file_ino, file_size):
    """A cursor that no longer fits the file means it shrank or was replaced. Drop that role's slot."""
    if not saved_ino:
        return
    if file_ino != saved_ino or file_size < saved_pos:
        drop_legacy(key_path, role)


def observe(key_path, legacy, role, ino, file_size):
    """Drop the role when this file is a different inode or shorter than the recorded legacy size."""
    if not isinstance(legacy, dict):
        return
    slot = legacy.get(role)
    if not isinstance(slot, list) or len(slot) < 2:
        return
    try:
        rec_ino = int(slot[0])
        rec_size = int(slot[1])
    except (TypeError, ValueError):
        return
    if ino != rec_ino or int(file_size) < rec_size:
        legacy.pop(role, None)
        drop_legacy(key_path, role)


def legacy_allows(key_path, legacy, role, ino, file_size, end, path):
    """True when an unsigned record ending at `end` is still inside this role's allowance."""
    observe(key_path, legacy, role, ino, file_size)
    if not isinstance(legacy, dict):
        return False
    slot = legacy.get(role)
    if not isinstance(slot, list) or len(slot) < 2:
        return False
    try:
        rec_ino = int(slot[0])
        rec_size = int(slot[1])
    except (TypeError, ValueError):
        return False
    if ino != rec_ino:
        return False
    if len(slot) < 3 or not isinstance(slot[2], str) or not slot[2]:
        # Historical [inode, size], or a present digest that is empty. Empty is not a match.
        if len(slot) >= 3:
            return False
        return end <= rec_size
    try:
        got = digest_prefix(path, rec_size)
    except OSError:
        return False
    try:
        match = hmac.compare_digest(got, slot[2])
    except (TypeError, ValueError):
        return False
    return bool(match) and end <= rec_size


def ensure_inbox_key(inbox, pull_inbox=None):
    """Create the agent's inbox key if it does not exist (owner-only, O_EXCL) and return it. The first creation records the
    inbox files that already exist, so records written before signing existed stay readable (migration rule, see
    reject_reason): only bytes up to that size, in that same file, whose digest still matches, count as legacy."""
    path = inbox_key_path(inbox)
    have = read_inbox_key(path)
    if have:
        return have
    import secrets
    legacy = {}
    for role, p in (("inbox", inbox), ("pull", pull_inbox or _pull_beside(inbox))):
        slot = legacy_slot(p)
        if slot:
            legacy[role] = slot
    key = secrets.token_bytes(32)
    body = json.dumps({"v": KEY_VERSION, "key": key.hex(), "created": time.time(), "legacy": legacy}).encode()
    Path(path).parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return read_inbox_key(path)   # another writer won the race
    try:
        os.write(fd, body)
        os.fsync(fd)
    finally:
        os.close(fd)
    return {"key": key, "legacy": legacy}


def reject_reason(key, legacy, role, expect_to, rec, ino, end, path=None, file_size=None, key_path=None):
    """None when the record may be delivered, else why not. A record with no mac is accepted only when it lies wholly
    inside the part of the same file that existed when the key was created, and that part still matches. A shrink below
    the recorded size or a new inode removes that role. An empty digest is not a match. An old two-item slot still
    loads and has no content check."""
    if path is not None and file_size is not None and key_path is not None:
        observe(key_path, legacy, role, ino, file_size)
    if not isinstance(rec, dict):
        return "malformed"
    if "mac" in rec:
        return None if inbox_rec_ok(key, rec, expect_to) else "bad-mac"
    if path is None or file_size is None or key_path is None:
        return "unsigned"
    if legacy_allows(key_path, legacy, role, ino, file_size, end, path):
        return None
    return "unsigned"


# `import bridged` (oss/ on sys.path) and `from oss import bridged` must share this object, not two copies of the MAC.
import sys as _sys  # noqa: E402
if __name__ == "inbox_sig":
    _sys.modules.setdefault("oss.inbox_sig", _sys.modules[__name__])
elif __name__ == "oss.inbox_sig":
    _sys.modules.setdefault("inbox_sig", _sys.modules[__name__])

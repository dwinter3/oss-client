"""One inbox-record signer, shared by the daemon (oss/bridged.py) and the readers (oss/oss_mcp.py).

The MAC bytes are the SEC-INBOX-HMAC array. Do not reorder the fields or change the separators: already-signed
inboxes verify against these exact bytes. Call sites keep their old names; this module is the only copy of the logic.

A new legacy slot is [inode, size, digest]. An old slot is [inode, size]: it still loads with no content check, and the key's owner
upgrades it in place at its first look (upgrade_legacy); a process that does not own the key leaves it as it is. The allowance holds only while
that inode is unchanged and the file has not been observed shorter than the recorded size. A shrink below the
recorded size, a shrink below the reader's cursor, or a new inode removes that role from the key file. The rewrite
is atomic, mode 0600, O_NOFOLLOW, and copies the key hex unchanged. A digest mismatch leaves the slot in place.
"""
import errno, hashlib, hmac, json, os, re, stat, time  # noqa: E401,F401  (errno, stat, time, Path: no longer used here, kept so `inbox_sig.<name>` stays as before)
from pathlib import Path

# The key file's lifecycle (markers, classification, creation, re-creation, recovery) lives in inbox_keyfile.py (REF-INBOX-SIG-SPLIT-01). Every name stays
# importable from here, the same objects. inbox_keyfile imports nothing from this module at load time: it gets `_say` and `legacy_slot` through two hooks set just below.
import sys as _sys  # noqa: E402
try:
    from . import inbox_keyfile as _kf
except ImportError:      # a plain import (oss/ on sys.path), as oss_mcp.py does when run as a script
    import inbox_keyfile as _kf
_kf.set_event_hook(lambda event, **kw: _say(event, **kw))        # looked up at call time: a test that replaces on_event or legacy_slot still sees it
_kf.set_legacy_slot_hook(lambda path: legacy_slot(path))
InboxKeyError = _kf.InboxKeyError
InboxKeyLost = _kf.InboxKeyLost
KEY_VERSION = _kf.KEY_VERSION
LINK_UNSUPPORTED = _kf.LINK_UNSUPPORTED
LOST_TEXT = _kf.LOST_TEXT
REFUSE_LOG_EVERY = _kf.REFUSE_LOG_EVERY
_CLOCK = _kf._CLOCK
_MAC_SCAN_MAX = _kf._MAC_SCAN_MAX
_REFUSED_AT = _kf._REFUSED_AT
_agent_of = _kf._agent_of
_carries_mac = _kf._carries_mac
_create_key = _kf._create_key
_create_new = _kf._create_new
_marker_paths = _kf._marker_paths
_nonempty = _kf._nonempty
_pull_beside = _kf._pull_beside
_sizes = _kf._sizes
_write_marker = _kf._write_marker
_write_one_marker = _kf._write_one_marker
central_marker_path = _kf.central_marker_path
classify_key = _kf.classify_key
ensure_inbox_key = _kf.ensure_inbox_key
inbox_key_path = _kf.inbox_key_path
inbox_key_preflight = _kf.inbox_key_preflight
keyed_marker_path = _kf.keyed_marker_path
log_refused = _kf.log_refused
lost_text = _kf.lost_text
keyless_reason = _kf.keyless_reason
KEYLOG_TEXT_MAX = _kf.KEYLOG_TEXT_MAX
REFUSAL_TEXTS = _kf.REFUSAL_TEXTS
read_inbox_key = _kf.read_inbox_key
recover_inbox_key = _kf.recover_inbox_key
was_keyed = _kf.was_keyed

INBOX_MAC_LABEL = "oss-inbox-v1"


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


# SEC-INBOX-SIZECAP-01: the longest inbox line (record JSON, without its newline) any reader will look at. One constant, shared by every reader.
# Derivation from the hub's own limit (agent-bridge cloud/aws/lambda/handler.ts MAX_CHARS = 16000, counted by cleanText in code points):
#   message text   16000 code points x 6 bytes   = 96,000   (worst case after the pump's json.dumps(ensure_ascii=False): a control character
#                                                             becomes \u00XX, 6 bytes; an astral character is 4 UTF-8 bytes; quote and backslash 2)
#   vision block   4 images (ATT_MAX) x 1500 tokens (cloud/vision/describe.py maxTokens) x 6 bytes = 36,000   (the hub appends this to the text
#                                                             it delivers; the model's bytes per token are not bounded by the hub, so this is an allowance)
#   envelope and record fields: the tag and summary lines, sender (64), in_reply_to (128), respond_by, the reply hint, and the record's id, from, to
#                  (names are at most 128), at, seq, a 64-hex mac and its keys: allowance 16,384
#   total 148,384, rounded up to the next power of two. Generous on purpose: it stops megabyte lines, not long messages.
MAX_RECORD_BYTES = 262144
READ_CHUNK = 65536


def iter_lines(fh, start, end, cap=None, chunk=READ_CHUNK):
    """Whole lines of fh between byte offsets start and end, as (line_offset, length_with_newline, line_or_None), oldest first.

    A line longer than cap (default MAX_RECORD_BYTES) comes back with line None: it is measured and skipped as it is read, never held, so a
    huge line costs at most `chunk` plus `cap` bytes of memory however long it is. A final piece with no newline yet is not returned (the writer
    has not finished it; the caller's offset stays before it). Nothing here parses JSON or touches a key."""
    cap = MAX_RECORD_BYTES if cap is None else cap
    fh.seek(start)
    pos, line_start, length, over, cur = start, start, 0, False, bytearray()
    while pos < end:
        piece = fh.read(min(chunk, end - pos))
        if not piece:
            break
        pos += len(piece)
        i = 0
        while True:
            j = piece.find(b"\n", i)
            part = piece[i:] if j < 0 else piece[i:j]
            length += len(part)
            if not over:
                if len(cur) + len(part) > cap:
                    over, cur = True, bytearray()
                else:
                    cur += part
            if j < 0:
                break
            yield line_start, length + 1, (None if over else bytes(cur))
            line_start += length + 1
            length, over, cur, i = 0, False, bytearray(), j + 1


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


def _digest_fh(fh, size):
    """Digest of the first `size` bytes, read through one open file. The whole span when it is small, else a framed head and tail."""
    size = int(size)
    fh.seek(0)
    if size <= _WHOLE:
        return hashlib.sha256(fh.read(size)).hexdigest()
    head = fh.read(_EDGE)
    fh.seek(max(size - _EDGE, 0))
    tail = fh.read(_EDGE)
    return hashlib.sha256(b"e" + size.to_bytes(8, "big") + head + tail).hexdigest()


def digest_prefix(path, size):
    with open(path, "rb") as fh:
        return _digest_fh(fh, size)


# Set by the caller (bridged.py, oss_mcp.py) to its own logger, looked up at call time. Never given a key, a path or record text.
on_event = None


def _say(event, **kw):
    if on_event:
        on_event(event, **kw)


def _edit(key_path, fn):
    """Atomically rewrite the key file's JSON with fn(doc) -> bool (True: doc was changed). True when the file was rewritten. Only the key's
    owner can: a loose, foreign or symlinked file is left alone. The rewrite holds an exclusive lock and re-checks that the locked file is still
    the one at the path, so two readers editing at once cannot bring a change back from a stale copy. The key hex is never touched."""
    import fcntl
    key_path = os.path.expanduser(str(key_path))
    for _attempt in range(4):
        try:
            st = os.lstat(key_path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            return False
        try:
            fd = os.open(key_path, os.O_RDWR | os.O_NOFOLLOW)
        except OSError:
            return False
        tmp = None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                if os.lstat(key_path).st_ino != os.fstat(fd).st_ino:
                    continue                      # replaced while we waited for the lock: look again
            except OSError:
                return False
            raw = b""
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                raw += chunk
            try:
                doc = json.loads(raw.decode())
            except (ValueError, UnicodeError):
                return False
            if not isinstance(doc, dict):
                return False
            key_hex = doc.get("key")
            if not fn(doc) or doc.get("key") != key_hex:
                return False
            tmp = f"{key_path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.write(out, json.dumps(doc).encode())
                os.fsync(out)
            finally:
                os.close(out)
            os.replace(tmp, key_path)
            tmp = None
            return True
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            os.close(fd)
    return False


def drop_legacy(key_path, role):
    """Remove one role from the key file's legacy object (revocation). The key hex is copied unchanged."""
    def fn(doc):
        legacy = doc.get("legacy")
        if not isinstance(legacy, dict) or role not in legacy:
            return False
        legacy.pop(role, None)
        return True
    _edit(key_path, fn)


def upgrade_legacy(key_path, legacy, role, path):
    """SEC-INBOX-KEY-MIGRATE-02: a historical [inode, size] slot becomes [inode, size, digest of those bytes]. Trust step: the bytes present at
    the first look after the upgrade are blessed (the same trust the two-item slot already gave); after it the content is locked. Only in a
    process that owns the key (a non-owner leaves the slot alone), only when this is still that inode and the file is not shorter. The prefix
    is read through one open descriptor, under the key-file lock, and the slot on disk is checked again, so two readers upgrade once."""
    seen = []

    def fn(doc):
        lg = doc.get("legacy")
        slot = lg.get(role) if isinstance(lg, dict) else None
        seen.append(slot)
        if not (isinstance(slot, list) and len(slot) == 2):
            return False
        try:
            rec_ino, rec_size = int(slot[0]), int(slot[1])
            with open(path, "rb") as fh:
                st = os.fstat(fh.fileno())
                if st.st_ino != rec_ino or st.st_size < rec_size:
                    return False
                digest = _digest_fh(fh, rec_size)
        except (OSError, TypeError, ValueError):
            return False
        lg[role] = [rec_ino, rec_size, digest]
        seen[-1] = lg[role]
        return True

    if _edit(key_path, fn):
        legacy[role] = seen[-1]
        _say("inbox-key-legacy-upgraded", role=role)
    elif seen and isinstance(seen[-1], list) and len(seen[-1]) == 3:
        legacy[role] = seen[-1]                  # another reader already upgraded it: use its digest now


def note_cursor(key_path, role, saved_ino, saved_pos, file_ino, file_size):
    """A cursor that no longer fits the file means it shrank or was replaced. Drop that role's slot."""
    if not saved_ino:
        return
    if file_ino != saved_ino or file_size < saved_pos:
        drop_legacy(key_path, role)


def observe(key_path, legacy, role, ino, file_size, path=None):
    """Drop the role when this file is a different inode or shorter than the recorded legacy size. Otherwise, with `path`, upgrade an old
    two-item slot (see upgrade_legacy)."""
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
    elif len(slot) == 2 and path is not None:
        upgrade_legacy(key_path, legacy, role, path)


def legacy_allows(key_path, legacy, role, ino, file_size, end, path):
    """True when an unsigned record ending at `end` is still inside this role's allowance."""
    observe(key_path, legacy, role, ino, file_size, path)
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


def reject_reason(key, legacy, role, expect_to, rec, ino, end, path=None, file_size=None, key_path=None):
    """None when the record may be delivered, else why not. A record with no mac is accepted only when it lies wholly
    inside the part of the same file that existed when the key was created, and that part still matches. A shrink below
    the recorded size or a new inode removes that role. An empty digest is not a match. An old two-item slot still
    loads and has no content check."""
    if path is not None and file_size is not None and key_path is not None:
        observe(key_path, legacy, role, ino, file_size, path)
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

"""One inbox-record signer, shared by the daemon (oss/bridged.py) and the readers (oss/oss_mcp.py).

The MAC bytes are the SEC-INBOX-HMAC array. Do not reorder the fields or change the separators: already-signed
inboxes verify against these exact bytes. Call sites keep their old names; this module is the only copy of the logic.

A new legacy slot is [inode, size, digest]. An old slot is [inode, size]: it still loads with no content check, and the key's owner
upgrades it in place at its first look (upgrade_legacy); a process that does not own the key leaves it as it is. The allowance holds only while
that inode is unchanged and the file has not been observed shorter than the recorded size. A shrink below the
recorded size, a shrink below the reader's cursor, or a new inode removes that role from the key file. The rewrite
is atomic, mode 0600, O_NOFOLLOW, and copies the key hex unchanged. A digest mismatch leaves the slot in place.
"""
import errno, hashlib, hmac, json, os, re, stat, time  # noqa: E401
from pathlib import Path

INBOX_MAC_LABEL = "oss-inbox-v1"
KEY_VERSION = 1


class InboxKeyError(Exception):
    """The agent's inbox key is missing (when it must exist), unreadable, or not owner-only."""


class InboxKeyLost(InboxKeyError):
    """SEC-INBOX-RECREATE-01: the key existed before (its marker, or a signed record, proves it) and is gone. Nothing is delivered and no key is made
    on its own: the lines in the inbox cannot be told from lines an attacker added after deleting the key. `oss recover-key` is the way back."""


def inbox_key_path(inbox):
    return str(Path(os.path.expanduser(str(inbox)))) + ".key"


def keyed_marker_path(key_path):
    """`<inbox>.keyed`, beside the key: written when a key is first made (or first seen), and kept when the key file is deleted. It is the evidence
    that a missing key is a LOST key, not a first one. It holds no secret."""
    p = str(key_path)
    return (p[:-len(".key")] if p.endswith(".key") else p) + ".keyed"


def central_marker_path(key_path):
    """The second copy, outside the agent's own directory: `<oss home>/inbox-keyed/<sha256 of the key path>` for an inbox at
    `<oss home>/agents/NAME/inbox.jsonl`; None for any other layout. Deleting the agent directory's key (or everything beside it) leaves this."""
    p = Path(os.path.abspath(os.path.expanduser(str(key_path))))
    if p.parent.parent.name != "agents":
        return None
    return str(p.parent.parent.parent / "inbox-keyed" / hashlib.sha256(str(p).encode()).hexdigest()[:40])


def _marker_paths(key_path):
    return [m for m in (keyed_marker_path(key_path), central_marker_path(key_path)) if m]


def _write_one_marker(m):
    try:
        Path(m).parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(m, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError:
        return
    try:
        os.write(fd, json.dumps({"v": 1, "created": time.time()}).encode())
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_marker(key_path):
    """Best effort, O_EXCL, 0600, never over an existing file or a symlink. A missing marker only weakens the evidence."""
    for m in _marker_paths(key_path):
        _write_one_marker(m)


def was_keyed(key_path):
    """True when a key was made for this inbox before: either marker exists (even as something odd: an attacker's replacement counts as evidence too)."""
    for m in _marker_paths(key_path):
        try:
            os.lstat(m)
            return True
        except OSError:
            pass
    return False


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


def classify_key(path):
    """("absent"|"unreadable"|"mode"|"corrupt"|"ok", payload). Payload is the OSError type name, the key dict, or None.

    The two readers raise different sentences for the same fact; they share this classification and keep their own text.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ("lost", None) if was_keyed(path) else ("absent", None)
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
        if not all(os.path.lexists(m) for m in _marker_paths(path)):
            _write_marker(path)      # a key made before the markers existed, or one marker was lost: from now on its deletion is noticed
        return "ok", {"key": key, "legacy": d.get("legacy") if isinstance(d.get("legacy"), dict) else {}}
    except (OSError, ValueError, KeyError, TypeError):
        return "corrupt", None


LOST_TEXT = "inbox key removed; run `oss recover-key --agent NAME --yes`"   # short on purpose: the key-unusable lines cut at 80 characters


def lost_text(key_path):
    """LOST_TEXT with the agent named (the directory that holds the key)."""
    return LOST_TEXT.replace("NAME", _agent_of(key_path))


def read_inbox_key(path):
    """{"key": bytes, "legacy": {...}} or None when there is no key file. A key that exists but is not a regular owner-only
    file of this user, or does not parse, raises InboxKeyError: never treated as absent."""
    kind, payload = classify_key(path)
    if kind == "absent":
        return None
    if kind == "lost":
        log_refused(path)
        raise InboxKeyLost(lost_text(path))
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


_MAC_SCAN_MAX = 16 * 1024 * 1024
_REFUSED_AT = {}                 # key path -> clock time of the last inbox-key-recreate-refused line
REFUSE_LOG_EVERY = 60.0
_CLOCK = time.monotonic          # a test replaces this


def _nonempty(*paths):
    for p in paths:
        try:
            if os.stat(os.path.expanduser(str(p))).st_size > 0:
                return True
        except OSError:
            pass
    return False


def _carries_mac(path):
    """True when one of the first 16 MiB of path is a JSON object with a "mac" field: a signed record proves a key existed. Never raises."""
    try:
        with open(os.path.expanduser(str(path)), "rb") as fh:
            data = fh.read(_MAC_SCAN_MAX)
    except OSError:
        return False
    if b'"mac"' not in data:
        return False
    for line in data.split(b"\n"):
        if b'"mac"' in line:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and "mac" in rec:
                return True
    return False


def _agent_of(inbox):
    """The agent name: the name of the directory that holds the inbox (and its key)."""
    return Path(os.path.expanduser(str(inbox))).parent.name or "NAME"


def _sizes(inbox, pull_inbox):
    out = {}
    for role, p in (("inbox", inbox), ("pull", pull_inbox)):
        try:
            out[role] = os.stat(os.path.expanduser(str(p))).st_size
        except OSError:
            out[role] = 0
    return out


# os.link errnos that mean "this filesystem or mount does not do hard links" (link(2), and what FAT/exFAT, SMB/NFS shares, FUSE and some container
# mounts return): EPERM (FAT, many network and FUSE mounts), ENOTSUP / EOPNOTSUPP (same number on some platforms, so a set), ENOSYS (no link call at all),
# EXDEV (the temp file and the name are on different mounts) and EMLINK (link count limit). Not here: EEXIST (the race), EACCES, EROFS, ENOSPC, EIO.
LINK_UNSUPPORTED = frozenset(getattr(errno, n) for n in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EXDEV", "EMLINK") if hasattr(errno, n))


def _create_key(path, legacy):
    """O_EXCL, O_NOFOLLOW, 0600. The key file, then the marker. A race loser reads the winner's file."""
    import secrets
    key = secrets.token_bytes(32)
    body = json.dumps({"v": KEY_VERSION, "key": key.hex(), "created": time.time(), "legacy": legacy}).encode()
    Path(path).parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # The complete file appears under its name in one step (link fails if the name exists), so a loser of the race never reads a half-written key.
    tmp = f"{path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, body)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, path)
    except FileExistsError:
        return read_inbox_key(path)   # another writer won the race
    except OSError as e:
        if e.errno not in LINK_UNSUPPORTED:
            raise                      # anything else (EIO, EACCES, ENOSPC ...) is not "no hard links here": not masked
        # OC-KEY-LINK-FALLBACK-01: fail closed. No copy-then-rename fallback (that would lose the atomic, never-half-written publish), no key, no marker.
        _say("inbox-key-create-failed", reason="link-unsupported", errno=errno.errorcode.get(e.errno, str(e.errno)))
        raise InboxKeyError("this filesystem does not support hard links, which inbox key creation needs (" + errno.errorcode.get(e.errno, str(e.errno))
                            + f" in {Path(path).parent}); put OSS_HOME on a local filesystem") from None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    _write_marker(path)
    return {"key": key, "legacy": legacy}


def ensure_inbox_key(inbox, pull_inbox=None):
    """Create the agent's inbox key if it does not exist (owner-only, O_EXCL) and return it.

    FIRST creation (no key ever existed for this inbox): the inbox files that already exist are recorded as the legacy prefix, so records written
    before signing existed stay readable (migration rule, see reject_reason): only bytes up to that size, in that same file, whose digest still
    matches, count as legacy.

    RE-creation (SEC-INBOX-RECREATE-01): evidence that a key existed before is the `<inbox>.keyed` marker, or any record carrying a "mac" in the inbox
    or pull inbox. With a nonempty inbox or pull inbox that is a LOST key: whoever deleted it could have appended lines, and recording the current files
    as legacy would trust them. So no key is made, no legacy is recorded, the files are not touched, and InboxKeyLost is raised (one rate-limited
    `inbox-key-recreate-refused` line). `oss recover-key` is the explicit way back. With both files empty a new key with legacy {} is made
    (`inbox-key-recreated`)."""
    path = inbox_key_path(inbox)
    kind, payload = classify_key(path)
    if kind == "ok":
        return payload
    if kind not in ("absent", "lost"):
        return read_inbox_key(path)      # unreadable, loose, corrupt: raises, as before
    return _create_new(path, inbox, pull_inbox or _pull_beside(inbox), lost=(kind == "lost"))


def log_refused(key_path):
    """One rate-limited `inbox-key-recreate-refused` line (per key path, at most once per REFUSE_LOG_EVERY seconds): the agent and the recovery command.
    Called wherever a lost key is met: creation, the readers and the daemon, so the line is there whichever notices first."""
    now = _CLOCK()
    if now - _REFUSED_AT.get(key_path, -1e18) >= REFUSE_LOG_EVERY:
        _REFUSED_AT[key_path] = now
        agent = _agent_of(key_path)
        _say("inbox-key-recreate-refused", agent=agent, recover=f"oss recover-key --agent {agent} --yes")


def inbox_key_preflight(inbox, pull_inbox=None):
    """`oss join` calls this before it writes anything: raises InboxKeyLost when the key is lost and an inbox file has bytes (a read-only check)."""
    path = inbox_key_path(inbox)
    kind, _ = classify_key(path)
    if kind in ("absent", "lost"):
        pull = pull_inbox or _pull_beside(inbox)
        if (kind == "lost" or _carries_mac(inbox) or _carries_mac(pull)) and _nonempty(inbox, pull):
            log_refused(path)
            raise InboxKeyLost(lost_text(path))


def _create_new(path, inbox, pull, lost):
    prior = lost or was_keyed(path) or _carries_mac(inbox) or _carries_mac(pull)
    if prior:
        if _nonempty(inbox, pull):
            log_refused(path)
            raise InboxKeyLost(lost_text(path))
        made = _create_key(path, {})
        _say("inbox-key-recreated", agent=_agent_of(inbox))
        return made
    legacy = {}
    for role, p in (("inbox", inbox), ("pull", pull)):
        slot = legacy_slot(p)
        if slot:
            legacy[role] = slot
    return _create_key(path, legacy)


def recover_inbox_key(inbox, pull_inbox=None):
    """SEC-INBOX-RECREATE-01 explicit recovery: a new key with legacy {}. NO existing line is trusted and the inbox bytes are not touched, so old
    lines stay on disk and are rejected (unsigned, or bad-mac under the new key). Only when there is no usable key: a working key is not replaced.
    Returns {"key", "legacy", "sizes"}; raises InboxKeyError when a usable key exists. Logs `inbox-key-recovered` with the agent and the file sizes."""
    path = inbox_key_path(inbox)
    pull = pull_inbox or _pull_beside(inbox)
    kind, _ = classify_key(path)
    if kind == "ok":
        raise InboxKeyError("inbox key is present and usable: nothing to recover")
    if kind in ("corrupt", "mode", "unreadable"):
        try:
            os.unlink(path)               # a broken key file is replaced; unlink does not follow a symlink
        except FileNotFoundError:
            pass
        except OSError as e:
            raise InboxKeyError(f"inbox key cannot be replaced: {type(e).__name__}") from None
    made = _create_key(path, {})
    if not made:
        raise InboxKeyError("inbox key could not be created")
    sizes = _sizes(inbox, pull)
    _say("inbox-key-recovered", agent=_agent_of(inbox), inbox_bytes=sizes["inbox"], pull_bytes=sizes["pull"])
    return {**made, "sizes": sizes}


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

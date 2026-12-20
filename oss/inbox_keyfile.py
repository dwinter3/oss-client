"""The inbox key file's lifecycle, split out of inbox_sig.py (REF-INBOX-SIG-SPLIT-01, no behaviour change): the exceptions, the two key markers, the
classification of a key file (absent, lost, unreadable, loose, corrupt, ok), reading it, creating it (temp file plus hard link, fail closed when the
filesystem has no hard links), re-creating it (refused over a nonempty inbox) and `oss recover-key`'s recover_inbox_key.

Everything here is re-exported by oss/inbox_sig.py under its old name, so callers keep importing from there. The MAC, the record reader (iter_lines,
MAX_RECORD_BYTES), the legacy slots and their digests stay in inbox_sig.py. This module imports nothing from inbox_sig at load time (that would be a
cycle): the two things it needs from there, the event hook and `legacy_slot`, come in through two explicit hooks, `set_event_hook` and `set_legacy_slot_hook`,
which inbox_sig calls once as soon as it has imported this module. Their defaults are safe on their own: events are dropped, and no legacy slot is recorded (so
nothing already in an inbox is trusted: fail closed). inbox_sig's hooks look `_say` and `legacy_slot` up at call time, so a test that replaces
`inbox_sig.on_event` or `inbox_sig.legacy_slot` still sees it.
"""
import errno, hashlib, json, os, stat, time  # noqa: E401
from pathlib import Path

KEY_VERSION = 1


def _no_event(event, **fields):
    """The default event hook: drop the event."""


def _no_legacy_slot(path):
    """The default legacy-slot hook: no slot, so no existing line is trusted."""
    return None


_event_hook = _no_event
_legacy_slot_hook = _no_legacy_slot


def set_event_hook(fn):
    """Where this module's events go (fn(event, **fields)); None restores the default, which drops them."""
    global _event_hook
    _event_hook = fn or _no_event


def set_legacy_slot_hook(fn):
    """How a legacy slot ([inode, size, digest] of the bytes already in a file, or None) is computed; None restores the default (no slot)."""
    global _legacy_slot_hook
    _legacy_slot_hook = fn or _no_legacy_slot


def _emit(event, **fields):
    _event_hook(event, **fields)


class InboxKeyError(Exception):
    """The agent's inbox key is missing (when it must exist), unreadable, or not owner-only."""


class InboxKeyLost(InboxKeyError):
    """SEC-INBOX-RECREATE-01: the key existed before (its marker, or a signed record, proves it) and is gone. Nothing is delivered and no key is made
    on its own: the lines in the inbox cannot be told from lines an attacker added after deleting the key. `oss recover-key` is the way back.
    `reason` (OC-INBOX-EVIDENCE-TEXT-01) says which: "lost" (the key's marker proves it existed), "signed" (no key and no marker, but a signed record is
    in the inbox) or "too-large" (no key, and a file too big to check for signed records); the message is the matching text."""
    reason = "lost"

    def __init__(self, message="", reason="lost"):
        super().__init__(message)
        self.reason = reason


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


KEYLOG_TEXT_MAX = 160      # the most a key-error text is cut to in a log field: room for the longest refusal text (a 48-character agent name: 103-111 characters),
                           # and still a bound, so a hostile exception text cannot flood the log. The user-facing text is never cut.
LOST_TEXT = "inbox key removed; run `oss recover-key --agent NAME --yes`"   # short, so it stays readable in a log line


SIGNED_TEXT = "signed history but no key; run `oss recover-key --agent NAME --yes`"             # about 67 characters with a short name; log fields keep up to KEYLOG_TEXT_MAX
TOOLARGE_TEXT = "inbox too large to verify; run `oss recover-key --agent NAME --yes`"
REFUSAL_TEXTS = {"lost": LOST_TEXT, "signed": SIGNED_TEXT, "too-large": TOOLARGE_TEXT}


def lost_text(key_path, reason="lost"):
    """The refusal text for `reason` with the agent named (the directory that holds the key). "lost" is LOST_TEXT, as before."""
    return REFUSAL_TEXTS[reason].replace("NAME", _agent_of(key_path))


def keyless_reason(*inbox_files):
    """For a keyless, markerless inbox: None when no file carries evidence (legacy, unsigned: delivered), "signed" when a file has a signed record,
    "too-large" when the only evidence is a file over MAC_SCAN_HARD_CAP (it cannot be checked)."""
    hits = [p for p in inbox_files if _carries_mac(p)]
    if not hits:
        return None
    for p in hits:
        try:
            if os.path.getsize(os.path.expanduser(str(p))) <= MAC_SCAN_HARD_CAP:
                return "signed"
        except OSError:
            pass
    return "too-large"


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


_MAC_LINE_MAX = 262144           # a line longer than this is not parsed (inbox_sig.MAX_RECORD_BYTES: every reader rejects such a line anyway)
_MAC_CHUNK = 1024 * 1024
MAC_SCAN_HARD_CAP = 256 * 1024 * 1024   # a keyless, markerless inbox file larger than this is not scanned: it is treated as ambiguous (refused)
_MAC_SCAN_MAX = MAC_SCAN_HARD_CAP   # the old name (inbox_sig re-exports it): files up to this size are scanned whole
_MAC_CACHE = {}                  # (abs path, inode, size, mtime_ns) -> bool; small, cleared when it grows
_MAC_CACHE_MAX = 256


def _scan_mac(path):
    """The uncached scan: True when a whole line anywhere in the file is a JSON object with a TOP-LEVEL "mac" key. The WHOLE file is read (a signed line can sit
    anywhere: after a legacy prefix, or before more unsigned lines), in 1 MiB chunks and in linear time: each chunk is split into lines once, the unterminated
    rest is carried to the next chunk. Only a line containing the bytes "mac" is parsed, and a line over _MAC_LINE_MAX bytes is skipped unparsed. Never raises."""
    discard = False                      # inside an oversize line: drop everything up to its newline
    carry = b""
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_MAC_CHUNK)
                if not chunk:
                    break
                lines = (carry + chunk).split(b"\n")
                carry = lines.pop()
                if discard:
                    if lines:                                  # a newline arrived: the first piece ends the oversize line
                        lines, discard = lines[1:], False
                    else:
                        carry = b""                            # still inside it
                for line in lines:
                    if _line_has_mac(line):
                        return True
                if len(carry) > _MAC_LINE_MAX:
                    carry, discard = b"", True
    except OSError:
        return False
    return not discard and bool(carry) and _line_has_mac(carry)


def _line_has_mac(line):
    if len(line) > _MAC_LINE_MAX or b"mac" not in line:
        return False
    try:
        rec = json.loads(line)
    except ValueError:
        return False
    return isinstance(rec, dict) and "mac" in rec


def _carries_mac(path):
    """True when the inbox file at path holds a line that is a JSON object with a top-level "mac" key (a signed record proves a key existed), or when the file
    is larger than MAC_SCAN_HARD_CAP (it cannot be checked, so it is ambiguous: logged once as `inbox-key-scan-refused`, reason too-large). The answer is
    cached per (path, inode, size, mtime), so a poll loop or has() does not rescan an unchanged file. Never raises."""
    p = os.path.abspath(os.path.expanduser(str(path)))
    try:
        st = os.stat(p)
    except OSError:
        return False
    key = (p, st.st_ino, st.st_size, st.st_mtime_ns)
    hit = _MAC_CACHE.get(key)
    if hit is not None:
        return hit
    if st.st_size > MAC_SCAN_HARD_CAP:
        found = True
        _emit("inbox-key-scan-refused", reason="too-large", file=os.path.basename(p), bytes=st.st_size, cap=MAC_SCAN_HARD_CAP)
    else:
        found = _scan_mac(p)
    if len(_MAC_CACHE) >= _MAC_CACHE_MAX:
        _MAC_CACHE.clear()
    _MAC_CACHE[key] = found
    return found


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
        _emit("inbox-key-create-failed", reason="link-unsupported", errno=errno.errorcode.get(e.errno, str(e.errno)))
        raise InboxKeyError("this filesystem does not support hard links (or a protected directory refused one), which inbox key creation needs (" + errno.errorcode.get(e.errno, str(e.errno))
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


def log_refused(key_path, reason="lost"):
    """One rate-limited `inbox-key-recreate-refused` line (per key path, at most once per REFUSE_LOG_EVERY seconds): the agent and the recovery command.
    Called wherever a lost key is met: creation, the readers and the daemon, so the line is there whichever notices first."""
    now = _CLOCK()
    if now - _REFUSED_AT.get(key_path, -1e18) >= REFUSE_LOG_EVERY:
        _REFUSED_AT[key_path] = now
        agent = _agent_of(key_path)
        _emit("inbox-key-recreate-refused", agent=agent, recover=f"oss recover-key --agent {agent} --yes", **({} if reason == "lost" else {"why": reason}))


def inbox_key_preflight(inbox, pull_inbox=None):
    """`oss join` calls this before it writes anything: raises InboxKeyLost when the key is lost and an inbox file has bytes (a read-only check)."""
    path = inbox_key_path(inbox)
    kind, _ = classify_key(path)
    if kind in ("absent", "lost"):
        pull = pull_inbox or _pull_beside(inbox)
        why = "lost" if kind == "lost" else keyless_reason(inbox, pull)
        if why and _nonempty(inbox, pull):
            log_refused(path, why)
            raise InboxKeyLost(lost_text(path, why), why)


def _create_new(path, inbox, pull, lost):
    why = "lost" if (lost or was_keyed(path)) else keyless_reason(inbox, pull)
    if why:
        if _nonempty(inbox, pull):
            log_refused(path, why)
            raise InboxKeyLost(lost_text(path, why), why)
        made = _create_key(path, {})
        _emit("inbox-key-recreated", agent=_agent_of(inbox))
        return made
    legacy = {}
    for role, p in (("inbox", inbox), ("pull", pull)):
        slot = _legacy_slot_hook(p)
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
    _emit("inbox-key-recovered", agent=_agent_of(inbox), inbox_bytes=sizes["inbox"], pull_bytes=sizes["pull"])
    return {**made, "sizes": sizes}


# `import inbox_keyfile` (oss/ on sys.path) and `from oss import inbox_keyfile` must share this object, as inbox_sig does for itself.
import sys as _sys  # noqa: E402
if __name__ == "inbox_keyfile":
    _sys.modules.setdefault("oss.inbox_keyfile", _sys.modules[__name__])
elif __name__ == "oss.inbox_keyfile":
    _sys.modules.setdefault("inbox_keyfile", _sys.modules[__name__])

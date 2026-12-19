"""One inbox-record signer, shared by the daemon (oss/bridged.py) and the readers (oss/oss_mcp.py).

The MAC bytes are the SEC-INBOX-HMAC array. Do not reorder the fields or change the separators: already-signed
inboxes verify against these exact bytes. Call sites keep their old names; this module is the only copy of the logic.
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


def ensure_inbox_key(inbox, pull_inbox=None):
    """Create the agent's inbox key if it does not exist (owner-only, O_EXCL) and return it. The first creation records the
    inbox files that already exist, so records written before signing existed stay readable (migration rule, see
    reject_reason): only bytes up to that size, in that same file, count as legacy."""
    path = inbox_key_path(inbox)
    have = read_inbox_key(path)
    if have:
        return have
    import secrets
    legacy = {}
    for role, p in (("inbox", inbox), ("pull", pull_inbox or _pull_beside(inbox))):
        try:
            st = os.stat(os.path.expanduser(str(p)))
            legacy[role] = [st.st_ino, st.st_size]
        except OSError:
            pass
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


def reject_reason(key, legacy, role, expect_to, rec, ino, end):
    """None when the record may be delivered, else why not. A record with no mac is accepted only when it lies wholly
    inside the part of the same file that existed when the key was created. A legacy slot that is not a two-item list
    is unsigned (the reader rule; the daemon uses this same function)."""
    if not isinstance(rec, dict):
        return "malformed"
    if "mac" in rec:
        return None if inbox_rec_ok(key, rec, expect_to) else "bad-mac"
    bound = legacy.get(role)
    if isinstance(bound, list) and len(bound) == 2 and bound[0] == ino and end <= bound[1]:
        return None
    return "unsigned"


# `import bridged` (oss/ on sys.path) and `from oss import bridged` must share this object, not two copies of the MAC.
import sys as _sys  # noqa: E402
if __name__ == "inbox_sig":
    _sys.modules.setdefault("oss.inbox_sig", _sys.modules[__name__])
elif __name__ == "oss.inbox_sig":
    _sys.modules.setdefault("inbox_sig", _sys.modules[__name__])

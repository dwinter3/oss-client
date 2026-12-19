"""`oss capture`: read a harness's local state, redact secrets, normalise to records, write envelopes as JSONL.

Output under --out: one object per record at <scope>/<harness>/<type>/<yyyy>/<id>.json.enc (the envelope as JSON),
the same key layout the network store uses minus tenants/<tenant>/, so push and pull map 1:1; plus summary.json (counts only).
By default each object is sealed with the local at-rest key (alg local-aesgcm-v1, localkey.py); alg "none" is plaintext.
Objects are immutable and keyed by content hash, so re-running never rewrites or duplicates one. Nothing is written before redaction; matched secret values are never printed."""
import hashlib, json, os
from collections import Counter
from pathlib import Path

from .. import files
from . import RECORD_TYPES, SCHEMA_VERSION, claude_src, codex_src, crypto, envelope, localkey
from .redact import Redactor
from .sources_common import excerpt, iso, parse_since

EXCERPT = 280


def record_id(rtype, harness, source, line, payload):
    blob = json.dumps([rtype, harness, source, line, payload], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def _private_dirs(root, leaf):
    cur = root
    for part in leaf.relative_to(root).parts:
        cur = cur / part
        if not cur.exists():
            cur.mkdir(mode=0o700)


def _is_plaintext(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("alg") == "none"
    except (OSError, ValueError, AttributeError):
        return False


def build(item, harness, agent, red, full):
    rtype, source, line, created, session, payload = item
    payload = red.clean(payload)          # redact first, so truncation can never leave half a secret
    source = red.text(source)
    if rtype == "history.turn":
        text = payload.pop("text", "")
        payload["text_excerpt"] = excerpt(text, EXCERPT)
        if full:
            payload["text"] = text
    return {"v": SCHEMA_VERSION, "id": record_id(rtype, harness, source, line, payload), "type": rtype,
            "harness": harness, "source": source, "created_at": created,
            "provenance": {"agent": agent or harness, "session": session}, "payload": payload}


def capture(harness, out, user_home=None, scope="personal", since=None, full=False, agent=None, projects=None,
            workspace=None, alg="none"):
    home = Path(user_home or os.path.expanduser("~"))
    cutoff = parse_since(since)
    red, stats = Redactor(), Counter()
    if harness == "claude":
        items = claude_src.read(home, scope, full, projects, workspace, stats)
    elif harness == "codex":
        items = codex_src.read(home, scope, full, workspace, stats)
    else:
        raise ValueError(f"capture supports claude and codex in this build, not {harness!r}")
    out = Path(out)
    out.mkdir(parents=True, mode=0o700, exist_ok=True)
    added, total, seen = Counter(), Counter(), set()
    lk = None
    try:
        for item in items:
            if cutoff and (item[3] or "") < cutoff:
                stats["skipped_since"] += 1
                continue
            rec = build(item, harness, agent, red, full)
            path = out / envelope.object_key(envelope.routing(rec, scope))
            if (rec["id"], scope) in seen:
                continue
            seen.add((rec["id"], scope))
            total[rec["type"]] += 1
            if not path.exists():       # objects are immutable: an existing one is never re-sealed (a new nonce would rewrite it)
                if alg == crypto.LOCAL_ALG and lk is None:
                    try:
                        lk = localkey.get_or_create()      # first use creates the key; read only here, on the encrypt path
                    except (localkey.LocalKeyError, OSError) as e:
                        raise ValueError(f"cannot get the local at-rest key: {e}") from None
                env = envelope.seal(rec, alg, scope=scope, lk=lk)
                _private_dirs(out, path.parent)
                files.atomic_write(path, json.dumps(env, ensure_ascii=False, sort_keys=True) + "\n", 0o600)
                added[rec["type"]] += 1
            elif alg != "none" and _is_plaintext(path):
                stats["left_plaintext"] += 1     # an object from before encryption was the default stays as it is
    finally:
        if lk:
            lk.wipe()
    counts = {t: total[t] for t in RECORD_TYPES}
    added = {t: added[t] for t in RECORD_TYPES}
    summary = {"schema": SCHEMA_VERSION, "harness": harness, "scope": scope, "alg": alg, "full": bool(full),
               "since": cutoff, "records_added": added, "records_total": counts,
               "redactions": red.summary(), "settings_denied": stats["settings_denied"],
               "settings_not_allowlisted": stats["settings_unlisted"], "skipped_by_since": stats["skipped_since"],
               "existing_plaintext_objects": stats["left_plaintext"]}
    files.atomic_write(out / "summary.json", json.dumps(summary, indent=2) + "\n", 0o600)
    return summary

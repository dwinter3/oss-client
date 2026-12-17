"""`oss capture`: read a harness's local state, redact secrets, normalise to records, write envelopes as JSONL.

Output under --out: one file per record type (<type>.jsonl, one envelope per line, append-only by record id) and
summary.json (counts only). Nothing is written before redaction; matched secret values are never printed."""
import hashlib, json, os
from collections import Counter
from pathlib import Path

from .. import files
from . import RECORD_TYPES, SCHEMA_VERSION, claude_src, codex_src, envelope
from .redact import Redactor
from .sources_common import excerpt, iso, parse_since

EXCERPT = 280


def record_id(rtype, harness, source, line, payload):
    blob = json.dumps([rtype, harness, source, line, payload], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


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


def _existing(path):
    ids = {}
    try:
        for ln in Path(path).read_text(encoding="utf-8").splitlines():
            try:
                ids[json.loads(ln)["id"]] = ln
            except (ValueError, KeyError):
                continue
    except OSError:
        pass
    return ids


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
    new = {t: {} for t in RECORD_TYPES}
    for item in items:
        if cutoff and (item[3] or "") < cutoff:
            stats["skipped_since"] += 1
            continue
        rec = build(item, harness, agent, red, full)
        env = envelope.seal(rec, alg)
        new[rec["type"]][rec["id"]] = json.dumps(env, ensure_ascii=False, sort_keys=True)
    out = Path(out)
    out.mkdir(parents=True, mode=0o700, exist_ok=True)
    counts, added = {}, {}
    for rtype, recs in new.items():
        path = out / f"{rtype}.jsonl"
        have = _existing(path)
        added[rtype] = len([i for i in recs if i not in have])
        have.update(recs)
        counts[rtype] = len(have)
        if recs:
            files.atomic_write(path, "".join(have[i] + "\n" for i in sorted(have)), 0o600)
    summary = {"schema": SCHEMA_VERSION, "harness": harness, "scope": scope, "alg": alg, "full": bool(full),
               "since": cutoff, "records_added": added, "records_total": counts,
               "redactions": red.summary(), "settings_denied": stats["settings_denied"],
               "settings_not_allowlisted": stats["settings_unlisted"], "skipped_by_since": stats["skipped_since"]}
    files.atomic_write(out / "summary.json", json.dumps(summary, indent=2) + "\n", 0o600)
    return summary

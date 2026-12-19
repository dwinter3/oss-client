"""Claude Code reader: transcripts, memory files, CLAUDE.md, harness-neutral settings. Yields raw items
(type, source, line, created_at, session, payload); redaction and hashing happen in capture.py."""
from contextlib import closing
from itertools import islice
import os, re
from collections import Counter
from pathlib import Path

from . import settings
from .redact import Redactor
from .sources_common import (check_path, display, frontmatter, iso, iter_dir, iter_jsonl,
                             load_json_dict, mtime_iso, read_text, sections)

HARNESS = "claude"
FILE_KEYS = ("file_path", "path", "notebook_path")
FACT_TYPES = {"user": "memory.fact", "project": "memory.fact", "reference": "memory.fact",
              "feedback": "convention", "decision": "decision"}
TEAM_MEMORY = {"project", "reference", "decision"}   # user/feedback memories are personal, never team-scoped


def encode_dir(path):
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _safe_session(val):
    if not isinstance(val, str) or not val:
        return None
    return Redactor().text(val)


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def turn_payload(role, blocks, full):
    texts = [b["text"] for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str)]
    tools = Counter(b["name"] if isinstance(b.get("name"), str) and b["name"] else "?"
                    for b in blocks if b.get("type") == "tool_use")
    refs = []
    for b in blocks:
        if b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
            for k in FILE_KEYS:
                v = b["input"].get(k)
                if isinstance(v, str) and v not in refs:
                    refs.append(v)
    text = "\n".join(t for t in texts if t)
    return text, tools, refs[:20]


def transcripts(projdir, home, full, cwds, stats=None):
    for f in iter_dir(projdir, home, stats):
        if not f.name.endswith(".jsonl"):
            continue
        src = display(f, home)
        for n, d in iter_jsonl(f, home, stats):
            if isinstance(d.get("cwd"), str):
                cwds[d["cwd"]] += 1
            role = d.get("type")
            if role not in ("user", "assistant") or d.get("isMeta") or not isinstance(d.get("message"), dict):
                continue
            blocks = _blocks(d["message"].get("content"))
            if blocks and all(b.get("type") == "tool_result" for b in blocks):
                continue   # tool output is not a turn
            text, tools, refs = turn_payload(role, blocks, full)
            if not text and not tools:
                continue
            p = {"role": role, "text": text, "tool_calls": [{"name": k, "count": v} for k, v in sorted(tools.items())],
                 "file_refs": refs}
            yield ("history.turn", src, n, iso(d.get("timestamp")), _safe_session(d.get("sessionId")), p)


def memory_items(memdir, home, scope, stats=None):
    for f in iter_dir(memdir, home, stats):
        if not f.name.endswith(".md") or f.name == "MEMORY.md":
            continue
        raw = read_text(f, roots=home, stats=stats)
        if raw is None:
            continue
        fm, body = frontmatter(raw)
        mtype = fm.get("type") or "project"
        rtype = FACT_TYPES.get(mtype)
        if not rtype or (scope == "team" and mtype not in TEAM_MEMORY):
            continue
        yield (rtype, display(f, home), None, mtime_iso(f), None,
               {"name": fm.get("name") or f.stem, "description": fm.get("description", ""), "mtype": mtype,
                "text": body.strip()[:8000]})


def guidance_items(path, home, heading_key="heading", stats=None, roots=None):
    raw = read_text(path, roots=home if roots is None else roots, stats=stats)
    if raw is None:
        return
    ts = mtime_iso(path)
    for head, body in sections(raw):
        yield ("convention", display(path, home), None, ts, None,
               {"name": head, "origin": Path(path).name, "text": body})


def setting_items(path, home, stats, roots=None):
    obj = load_json_dict(path, home if roots is None else roots, stats)
    if obj is None:
        return
    kept, denied, unlisted = settings.filter_settings(HARNESS, obj, stats)
    stats["settings_denied"] += denied
    stats["settings_unlisted"] += unlisted
    ts = mtime_iso(path)
    for native, neutral, value in kept:
        yield ("setting", display(path, home), None, ts, None,
               {"key": neutral, "native_key": native, "value": value})


def read(home, scope, full, projects=None, workspace=None, stats=None):
    home = Path(home)
    root = home / ".claude"
    stats = stats if stats is not None else Counter()
    if os.path.lexists(root) and not check_path(root, home, stats, expect="dir"):
        return
    pdir = root / "projects"
    want = {encode_dir(p) if os.sep in str(p) else str(p) for p in (projects or [])}
    dirs = []
    for d in iter_dir(pdir, home, stats):
        if want and d.name not in want:
            continue
        if not d.is_symlink() and not d.is_dir():
            continue
        if check_path(d, home, stats, expect="dir"):
            dirs.append(d)
    seen_ws = set()
    for d in dirs:
        cwds = Counter()
        if scope == "personal":
            yield from transcripts(d, home, full, cwds, stats)
        yield from memory_items(d / "memory", home, scope, stats)
        ws = Path(workspace) if workspace else None
        if ws is None:
            for c in list(cwds):
                if encode_dir(c) == d.name and Path(c).is_dir():
                    ws = Path(c)
                    break
            if ws is None and scope == "team":   # no transcripts read: recover the cwd from the first line that has one
                for f in [p for p in iter_dir(d, home, stats) if p.name.endswith(".jsonl")][:3]:
                    with closing(iter_jsonl(f, home, stats)) as rows:
                        for _, row in islice(rows, 50):
                            c = row.get("cwd")
                            if isinstance(c, str) and encode_dir(c) == d.name and Path(c).is_dir():
                                ws = Path(c)
                                break
                    if ws:
                        break
        if ws and ws not in seen_ws:
            seen_ws.add(ws)
            ws_roots = (home, ws)
            yield from guidance_items(ws / "CLAUDE.md", home, stats=stats, roots=ws_roots)
            yield from setting_items(ws / ".claude" / "settings.json", home, stats, roots=ws_roots)
    if scope == "personal":
        yield from guidance_items(root / "CLAUDE.md", home, stats=stats, roots=home)
        yield from setting_items(root / "settings.json", home, stats, roots=home)

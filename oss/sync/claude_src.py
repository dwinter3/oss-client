"""Claude Code reader: transcripts, memory files, CLAUDE.md, harness-neutral settings. Yields raw items
(type, source, line, created_at, session, payload); redaction and hashing happen in capture.py."""
import json, os, re
from collections import Counter
from pathlib import Path

from . import settings
from .sources_common import display, frontmatter, iso, mtime_iso, read_text, sections

HARNESS = "claude"
FILE_KEYS = ("file_path", "path", "notebook_path")
FACT_TYPES = {"user": "memory.fact", "project": "memory.fact", "reference": "memory.fact",
              "feedback": "convention", "decision": "decision"}
TEAM_MEMORY = {"project", "reference", "decision"}   # user/feedback memories are personal, never team-scoped


def encode_dir(path):
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in (content or []) if isinstance(b, dict)]


def turn_payload(role, blocks, full):
    texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
    tools = Counter(b.get("name", "?") for b in blocks if b.get("type") == "tool_use")
    refs = []
    for b in blocks:
        if b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
            for k in FILE_KEYS:
                v = b["input"].get(k)
                if isinstance(v, str) and v not in refs:
                    refs.append(v)
    text = "\n".join(t for t in texts if t)
    return text, tools, refs[:20]


def transcripts(projdir, home, full, cwds):
    for f in sorted(Path(projdir).glob("*.jsonl")):
        src = display(f, home)
        with open(f, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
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
                yield ("history.turn", src, n, iso(d.get("timestamp")), d.get("sessionId"), p)


def memory_items(memdir, home, scope):
    for f in sorted(Path(memdir).glob("*.md")):
        if f.name == "MEMORY.md":
            continue
        raw = read_text(f)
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


def guidance_items(path, home, heading_key="heading"):
    raw = read_text(path)
    if raw is None:
        return
    for head, body in sections(raw):
        yield ("convention", display(path, home), None, mtime_iso(path), None,
               {"name": head, "origin": Path(path).name, "text": body})


def setting_items(path, home, stats):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    kept, denied, unlisted = settings.filter_settings(HARNESS, obj if isinstance(obj, dict) else {})
    stats["settings_denied"] += denied
    stats["settings_unlisted"] += unlisted
    for native, neutral, value in kept:
        yield ("setting", display(path, home), None, mtime_iso(path), None,
               {"key": neutral, "native_key": native, "value": value})


def read(home, scope, full, projects=None, workspace=None, stats=None):
    home = Path(home)
    root = home / ".claude"
    stats = stats if stats is not None else Counter()
    pdir = root / "projects"
    want = {encode_dir(p) if os.sep in str(p) else str(p) for p in (projects or [])}
    dirs = [d for d in sorted(pdir.iterdir()) if d.is_dir() and (not want or d.name in want)] if pdir.is_dir() else []
    seen_ws = set()
    for d in dirs:
        cwds = Counter()
        if scope == "personal":
            yield from transcripts(d, home, full, cwds)
        yield from memory_items(d / "memory", home, scope)
        ws = Path(workspace) if workspace else None
        if ws is None:
            for c in list(cwds):
                if encode_dir(c) == d.name and Path(c).is_dir():
                    ws = Path(c)
                    break
            if ws is None and scope == "team":   # no transcripts read: recover the cwd from the first line that has one
                for f in sorted(d.glob("*.jsonl"))[:3]:
                    for line in (read_text(f, 200_000) or "").splitlines()[:50]:
                        try:
                            c = json.loads(line).get("cwd")
                        except (ValueError, AttributeError):
                            continue
                        if isinstance(c, str) and encode_dir(c) == d.name and Path(c).is_dir():
                            ws = Path(c)
                            break
                    if ws:
                        break
        if ws and ws not in seen_ws:
            seen_ws.add(ws)
            yield from guidance_items(ws / "CLAUDE.md", home)
            yield from setting_items(ws / ".claude" / "settings.json", home, stats)
    if scope == "personal":
        yield from guidance_items(root / "CLAUDE.md", home)
        yield from setting_items(root / "settings.json", home, stats)

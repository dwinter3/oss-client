"""Shared helpers for harness readers."""
import re, tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

MARK_RX = re.compile(r"<!-- oss:[\w.-]+ begin .*?-->.*?<!-- oss:[\w.-]+ end -->", re.S)
FMT = "%Y-%m-%dT%H:%M:%SZ"


def iso(ts):
    """Normalise a timestamp (ISO string or epoch seconds/ms) to UTC ISO-8601 Z; None if unparseable."""
    try:
        if isinstance(ts, (int, float)):
            ts = ts / 1000 if ts > 1e11 else ts
            return datetime.fromtimestamp(ts, timezone.utc).strftime(FMT)
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).strftime(FMT)
    except (ValueError, OSError, OverflowError):
        return None


def mtime_iso(p):
    return iso(Path(p).stat().st_mtime)


def parse_since(text, now=None):
    """'7d', '36h', '2026-12-01' or a full ISO time -> UTC ISO string."""
    if not text:
        return None
    now = now or datetime.now(timezone.utc)
    m = re.fullmatch(r"(\d+)([dhm])", text.strip())
    if m:
        unit = {"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]
        return (now - timedelta(**{unit: int(m.group(1))})).strftime(FMT)
    out = iso(text)
    if not out:
        raise ValueError(f"--since: cannot parse {text!r} (use 7d, 12h, a date or an ISO time)")
    return out


def excerpt(text, n=280):
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n - 1] + "…"


def display(p, home):
    s, h = str(p), str(home).rstrip("/")
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s


def read_text(p, limit=2_000_000):
    try:
        return Path(p).read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return None


def sections(text, cap=6000):
    """Split a markdown memory file (CLAUDE.md / AGENTS.md) into [(heading, body)] on #..### headings.
    Blocks written by `oss hydrate` are dropped first so a round trip never re-captures its own output."""
    text = MARK_RX.sub("", text)
    out, head, buf = [], "(preamble)", []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            out.append((head, body[:cap]))
    for line in text.splitlines():
        m = re.match(r"#{1,3}\s+(.+)", line)
        if m:
            flush()
            head, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    flush()
    return out


def frontmatter(text):
    """Tiny YAML-subset reader for memory files: name, description and (metadata.)type. -> (dict, body)."""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("\n---", 1)
    if len(parts) < 2:
        return {}, text
    fm = {}
    for line in parts[0].splitlines()[1:]:
        m = re.match(r"\s*([A-Za-z_][\w-]*):\s*(.*)", line)
        if m and m.group(2).strip():
            fm[m.group(1)] = m.group(2).strip().strip("\"'")
    return fm, parts[1].lstrip("-").lstrip("\n")


def load_toml(p):
    try:
        return tomllib.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

"""Shared helpers for harness readers."""
import fnmatch, json, re, stat, tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

MARK_RX = re.compile(r"<!-- oss:[\w.-]+ begin .*?-->.*?<!-- oss:[\w.-]+ end -->", re.S)
FMT = "%Y-%m-%dT%H:%M:%SZ"
MAX_LINE_BYTES = 1_000_000


def warn(stats, reason=None):
    """Count a skipped/bad harness input without recording its contents."""
    if stats is not None:
        stats["warnings"] += 1
        if reason:
            stats[f"warn_{reason}"] += 1


def iso(ts):
    """Normalise a timestamp (ISO string or epoch seconds/ms) to UTC ISO-8601 Z; None if unparseable."""
    try:
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            ts = ts / 1000 if ts > 1e11 else ts
            return datetime.fromtimestamp(ts, timezone.utc).strftime(FMT)
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).strftime(FMT)
    except (ValueError, OSError, OverflowError):
        return None


def mtime_iso(p):
    try:
        return iso(Path(p).stat().st_mtime)
    except OSError:
        return None


def check_path(path, roots, stats=None, expect="file"):
    """Verify `path` exists, stays within `roots` after symlink resolution, and has expected file/dir type."""
    p = Path(path)
    try:
        p.lstat()
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        warn(stats, "not_dir")
        return False
    except OSError:
        warn(stats, "unreadable")
        return False
    bases = []
    for r in (roots if isinstance(roots, (list, tuple, set)) else (roots,)):
        if r is not None:
            try:
                bases.append(Path(r).resolve(strict=False))
            except (OSError, RuntimeError):
                pass
    try:
        resolved = p.resolve(strict=False)
    except (OSError, RuntimeError):
        warn(stats, "symlink_outside_home")
        return False
    if bases and not any(resolved == b or resolved.is_relative_to(b) for b in bases):
        warn(stats, "symlink_outside_home")
        return False
    try:
        st = p.stat()
    except OSError:
        warn(stats, "unreadable")
        return False
    if expect == "file" and not stat.S_ISREG(st.st_mode):
        warn(stats, "not_file")
        return False
    if expect == "dir" and not stat.S_ISDIR(st.st_mode):
        warn(stats, "not_dir")
        return False
    return True


def iter_dir(path, roots, stats=None):
    """Deterministically list entries of a directory inside `roots`, counting warnings on bad/unreadable dirs."""
    if not check_path(path, roots, stats, expect="dir"):
        return []
    try:
        return sorted(Path(path).iterdir())
    except OSError:
        warn(stats, "unreadable")
        return []


def walk_matching(sdir, pattern, roots, stats=None):
    """Deterministically walk `sdir` for regular files matching `pattern`, never following symlinks outside `roots`."""
    if not check_path(sdir, roots, stats, expect="dir"):
        return
    seen = set()

    def _walk(d):
        try:
            key = Path(d).resolve(strict=True)
        except OSError:
            warn(stats, "unreadable")
            return
        if key in seen:
            return
        seen.add(key)
        for entry in iter_dir(d, roots, stats):
            if fnmatch.fnmatch(entry.name, pattern):
                if check_path(entry, roots, stats, expect="file"):
                    yield entry
                continue
            try:
                is_link = entry.is_symlink()
                is_dir = entry.is_dir()
            except OSError:
                warn(stats, "unreadable")
                continue
            if is_link:
                if check_path(entry, roots, stats, expect="dir" if is_dir else "file") and is_dir:
                    yield from _walk(entry)
            elif is_dir:
                if check_path(entry, roots, stats, expect="dir"):
                    yield from _walk(entry)

    yield from _walk(sdir)


def iter_jsonl(path, roots, stats=None, max_line=MAX_LINE_BYTES):
    """Yield (line_no, dict) from a JSONL file inside `roots`, skipping bad/huge/non-UTF-8 lines with warnings."""
    if not check_path(path, roots, stats, expect="file"):
        return
    try:
        fh = open(path, "rb")
    except OSError:
        warn(stats, "unreadable")
        return
    with fh:
        saw_nonempty = False
        n = 0
        while True:
            raw = fh.readline(max_line + 1)
            if not raw:
                break
            n += 1
            if len(raw) > max_line:
                saw_nonempty = True
                if not raw.endswith(b"\n"):
                    while True:
                        chunk = fh.readline(65536)
                        if not chunk or chunk.endswith(b"\n"):
                            break
                warn(stats, "huge_line")
                continue
            if not raw.strip():
                continue
            saw_nonempty = True
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                warn(stats, "bad_utf8")
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                warn(stats, "bad_json")
                continue
            if not isinstance(obj, dict):
                warn(stats, "bad_json")
                continue
            yield n, obj
        if not saw_nonempty:
            warn(stats, "empty")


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


def read_text(p, limit=2_000_000, roots=None, stats=None):
    if not check_path(p, () if roots is None else roots, stats, expect="file"):
        return None
    try:
        with open(p, "rb") as fh:
            raw = fh.read(limit + 1)
    except OSError:
        warn(stats, "unreadable")
        return None
    if not raw.strip():
        warn(stats, "empty")
        return None
    if len(raw) > limit:
        warn(stats, "huge_file")
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        warn(stats, "bad_utf8")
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


def load_json_dict(p, roots=None, stats=None, limit=MAX_LINE_BYTES):
    if not check_path(p, () if roots is None else roots, stats, expect="file"):
        return None
    try:
        with open(p, "rb") as fh:
            raw = fh.read(limit + 1)
    except OSError:
        warn(stats, "unreadable")
        return None
    if not raw.strip():
        warn(stats, "empty")
        return None
    if len(raw) > limit:
        warn(stats, "huge_line")
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        warn(stats, "bad_utf8")
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        warn(stats, "bad_json")
        return None
    if not isinstance(obj, dict):
        warn(stats, "bad_json")
        return None
    return obj


def load_toml(p, roots=None, stats=None, limit=MAX_LINE_BYTES):
    if not check_path(p, () if roots is None else roots, stats, expect="file"):
        return {}
    try:
        with open(p, "rb") as fh:
            raw = fh.read(limit + 1)
    except OSError:
        warn(stats, "unreadable")
        return {}
    if not raw.strip():
        warn(stats, "empty")
        return {}
    if len(raw) > limit:
        warn(stats, "huge_line")
        return {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        warn(stats, "bad_utf8")
        return {}
    try:
        obj = tomllib.loads(text)
    except ValueError:
        warn(stats, "bad_toml")
        return {}
    return obj if isinstance(obj, dict) else {}

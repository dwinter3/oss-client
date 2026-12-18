"""Codex reader: ~/.codex/sessions rollouts, AGENTS.md, config.toml (allowlisted, non-permission keys)."""
import json, os
from collections import Counter
from pathlib import Path

from . import settings
from .redact import Redactor
from .sources_common import (check_path, display, iso, iter_jsonl, load_toml, mtime_iso,
                             read_text, sections, walk_matching)

HARNESS = "codex"
FILE_KEYS = ("path", "file_path", "filepath", "file")
INJECTED = ("<environment_context", "<user_instructions", "# AGENTS.md instructions", "<permissions", "<turn_aborted")


def codex_home(home):
    return Path(os.environ.get("CODEX_HOME") or Path(home) / ".codex")


def _safe_session(val):
    if not isinstance(val, str) or not val:
        return None
    return Redactor().text(val)


def _text(content):
    if not isinstance(content, list):
        return ""
    return "\n".join(b["text"] for b in content if isinstance(b, dict)
                     and b.get("type") in ("input_text", "output_text", "text")
                     and isinstance(b.get("text"), str))


def rollouts(sdir, home, full, stats=None, roots=None):
    allowed = home if roots is None else roots
    for f in walk_matching(sdir, "rollout-*.jsonl", allowed, stats):
        src, session, pend, pend_ts, pend_line = display(f, home), None, Counter(), None, None
        refs = []

        def flush_tools():
            nonlocal pend, refs
            if pend:
                p = {"role": "assistant", "text": "", "tool_calls": [{"name": k, "count": v} for k, v in sorted(pend.items())],
                     "file_refs": refs[:20]}
                out = ("history.turn", src, pend_line, pend_ts, session, p)
                pend, refs = Counter(), []
                return out
            return None

        for n, d in iter_jsonl(f, allowed, stats):
            pl = d.get("payload")
            if not isinstance(pl, dict):
                continue
            if d.get("type") == "session_meta":
                sid = _safe_session(pl.get("id"))
                session = sid or session
                continue
            if d.get("type") != "response_item":
                continue
            kind = pl.get("type")
            if kind in ("function_call", "custom_tool_call", "local_shell_call"):
                if not pend:
                    pend_ts, pend_line = iso(d.get("timestamp")), n
                raw_name = pl.get("name")
                name = raw_name if isinstance(raw_name, str) and raw_name else ("shell" if kind == "local_shell_call" else "?")
                pend[name] += 1
                raw_args = pl.get("arguments")
                if isinstance(raw_args, dict):
                    args = raw_args
                elif isinstance(raw_args, str) and raw_args:
                    try:
                        args = json.loads(raw_args)
                    except ValueError:
                        args = {}
                else:
                    args = {}
                for k in FILE_KEYS:
                    if isinstance(args, dict) and isinstance(args.get(k), str) and args[k] not in refs:
                        refs.append(args[k])
            elif kind == "message" and pl.get("role") in ("user", "assistant"):
                t = flush_tools()
                if t:
                    yield t
                text = _text(pl.get("content"))
                if not text.strip() or text.lstrip().startswith(INJECTED):
                    continue
                p = {"role": pl["role"], "text": text, "tool_calls": [], "file_refs": []}
                yield ("history.turn", src, n, iso(d.get("timestamp")), session, p)
        t = flush_tools()
        if t:
            yield t


def guidance(path, home, stats=None, roots=None):
    raw = read_text(path, roots=home if roots is None else roots, stats=stats)
    if raw is None:
        return
    ts = mtime_iso(path)
    for head, body in sections(raw):
        yield ("convention", display(path, home), None, ts, None,
               {"name": head, "origin": Path(path).name, "text": body})


def read(home, scope, full, workspace=None, stats=None):
    home = Path(home)
    stats = stats if stats is not None else Counter()
    ch = codex_home(home)
    ch_roots = (home, ch) if os.environ.get("CODEX_HOME") else (home,)
    if scope == "personal":
        if not os.path.lexists(ch) or check_path(ch, ch_roots, stats, expect="dir"):
            yield from rollouts(ch / "sessions", home, full, stats=stats, roots=ch_roots)
            yield from guidance(ch / "AGENTS.md", home, stats=stats, roots=ch_roots)
            cfg = ch / "config.toml"
            obj = load_toml(cfg, roots=ch_roots, stats=stats)
            if obj:
                kept, denied, unlisted = settings.filter_settings(HARNESS, obj, stats)
                stats["settings_denied"] += denied
                stats["settings_unlisted"] += unlisted
                ts = mtime_iso(cfg)
                for native, neutral, value in kept:
                    yield ("setting", display(cfg, home), None, ts, None,
                           {"key": neutral, "native_key": native, "value": value})
    if workspace:
        ws = Path(workspace)
        yield from guidance(ws / "AGENTS.md", home, stats=stats, roots=(home, ws))

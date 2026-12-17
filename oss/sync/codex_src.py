"""Codex reader: ~/.codex/sessions rollouts, AGENTS.md, config.toml (allowlisted, non-permission keys)."""
import json, os
from collections import Counter
from pathlib import Path

from . import settings
from .sources_common import display, iso, load_toml, mtime_iso, read_text, sections

HARNESS = "codex"
FILE_KEYS = ("path", "file_path", "filepath", "file")
INJECTED = ("<environment_context", "<user_instructions", "# AGENTS.md instructions", "<permissions", "<turn_aborted")


def codex_home(home):
    return Path(os.environ.get("CODEX_HOME") or Path(home) / ".codex")


def _text(content):
    return "\n".join(b.get("text", "") for b in (content or []) if isinstance(b, dict)
                     and b.get("type") in ("input_text", "output_text", "text"))


def rollouts(sdir, home, full):
    for f in sorted(Path(sdir).rglob("rollout-*.jsonl")):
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
        with open(f, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                pl = d.get("payload") if isinstance(d, dict) else None
                if not isinstance(pl, dict):
                    continue
                if d.get("type") == "session_meta":
                    session = pl.get("id") or session
                    continue
                if d.get("type") != "response_item":
                    continue
                kind = pl.get("type")
                if kind in ("function_call", "custom_tool_call", "local_shell_call"):
                    if not pend:
                        pend_ts, pend_line = iso(d.get("timestamp")), n
                    pend[pl.get("name") or ("shell" if kind == "local_shell_call" else "?")] += 1
                    try:
                        args = json.loads(pl.get("arguments") or "{}")
                    except ValueError:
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


def guidance(path, home):
    raw = read_text(path)
    if raw is None:
        return
    for head, body in sections(raw):
        yield ("convention", display(path, home), None, mtime_iso(path), None,
               {"name": head, "origin": Path(path).name, "text": body})


def read(home, scope, full, workspace=None, stats=None):
    stats = stats if stats is not None else Counter()
    ch = codex_home(home)
    if scope == "personal":
        yield from rollouts(ch / "sessions", home, full)
        yield from guidance(ch / "AGENTS.md", home)
        cfg = ch / "config.toml"
        if cfg.is_file():
            kept, denied, unlisted = settings.filter_settings(HARNESS, load_toml(cfg))
            stats["settings_denied"] += denied
            stats["settings_unlisted"] += unlisted
            for native, neutral, value in kept:
                yield ("setting", display(cfg, home), None, mtime_iso(cfg), None,
                       {"key": neutral, "native_key": native, "value": value})
    if workspace:
        yield from guidance(Path(workspace) / "AGENTS.md", home)

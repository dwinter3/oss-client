"""Which harness settings may be captured. Two layers: a small allowlist of harness-neutral keys, and a denylist
checked first that always wins. Anything that grants permissions, runs commands, holds credentials or widens a
sandbox is never captured, whatever the allowlist says."""
import re

from .sources_common import warn

# normalised (lowercase, no _ or -) substrings; a key containing any of these is denied
DENY = ("permission", "dangerous", "bypass", "autoapprove", "approval", "sandbox", "yolo", "trust", "allowedtools",
        "allowlist", "disallowed", "hook", "mcp", "env", "apikey", "credential", "secret", "token", "password",
        "helper", "command", "notify", "writableroots", "network", "additionaldirectories", "defaultmode",
        "skip", "projects", "statusline", "plugin", "marketplace", "shell", "exec", "oauth", "login", "autoaccept")
DENY_VALUE = re.compile(r"(?i)dangerous|bypass|full-access|yolo|skip-permissions|acceptedits")

ALLOW = {   # harness -> {native key: neutral key}
    "claude": {"model": "model", "theme": "theme", "language": "language", "outputStyle": "output_style",
               "editorMode": "editor_mode", "verbose": "verbose", "cleanupPeriodDays": "transcript_retention_days"},
    "codex": {"model": "model", "model_reasoning_effort": "reasoning_effort",
              "model_reasoning_summary": "reasoning_summary", "model_verbosity": "verbosity",
              "file_opener": "file_opener", "personality": "personality"},
}


def is_denied(key, value=None):
    k = re.sub(r"[_\-\s.]", "", str(key)).lower()
    if any(d in k for d in DENY):
        return True
    return isinstance(value, str) and bool(DENY_VALUE.search(value))


def filter_settings(harness, obj, stats=None):
    """-> (kept [(native, neutral, value)], denied_count, unlisted_count). Only top-level scalar values are kept."""
    if obj is None:
        return [], 0, 0
    if not isinstance(obj, dict):
        warn(stats, "bad_settings")
        return [], 0, 0
    allow = ALLOW.get(harness, {})
    kept, denied, unlisted = [], 0, 0
    for k, v in sorted(obj.items(), key=lambda kv: str(kv[0])):
        if is_denied(k, v):
            denied += 1
        elif k in allow and isinstance(v, (str, int, float, bool)):
            kept.append((k, allow[k], v))
        else:
            unlisted += 1
    return kept, denied, unlisted

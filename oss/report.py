"""`oss doctor --report`: a plain-text diagnostic bundle that is safe to paste into a bug report.

Contents: oss version, OS, which harnesses are on PATH, how many agents are joined, whether the daemon answers, and the
last failing check. Every line passes through scrub(): the home directory becomes ~, every other absolute path becomes
<path>, URLs become <url>, email addresses <email>, and anything the secret scanner recognises (tokens, keys, bearer
strings, key=value secrets) is replaced. Message bodies are never read. Exit code: 1 if any check failed, else 0
(zero joined agents is 0: nothing failed, and the report says so)."""
import os, platform, re, sys

from . import __version__, paths
from .sync.redact import Redactor

_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>)]+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_ABS = re.compile(r"(?<![\w~.:/<-])/(?:[\w.@+=%,-]+/)*[\w.@+=%,-]*")
_WINABS = re.compile(r"\b[A-Za-z]:\\[^\s'\"]*")


def _homes():
    seen = []
    for h in (os.path.expanduser("~"), os.path.realpath(os.path.expanduser("~")), os.environ.get("HOME", "")):
        h = h.rstrip("/\\")
        if len(h) > 1 and h not in seen:
            seen.append(h)
    return sorted(seen, key=len, reverse=True)


def scrub(text):
    s = str(text)
    for h in _homes():                      # before anything else, so ~ survives and the user name is gone
        s = re.sub(re.escape(h) + r"(?=$|[/\\\s'\"):,;])", "~", s)
    s = _URL.sub("<url>", s)
    s = _EMAIL.sub("<email>", s)
    s = _WINABS.sub("<path>", s)
    s = _ABS.sub("<path>", s)
    return Redactor().text(s)


def _agents():
    root = paths.home() / "agents"
    return sorted(p.name for p in root.iterdir() if (p / "agent.json").is_file()) if root.is_dir() else []


def build(checks_for=None):
    """(lines, exit_code). checks_for(name) -> [(check, ok, detail)]; injectable for tests."""
    from .cli import doctor_checks, registry, version_of
    checks_for = checks_for or doctor_checks
    names = _agents()
    results = {n: checks_for(n) for n in names}
    failed = [(i, c, d) for i, n in enumerate(names, 1) for c, ok, d in results[n] if ok is False]
    daemon = [ok for n in names for c, ok, _ in results[n] if c == "daemon socket"]
    if not names:
        daemon_line = "not checked (no agents joined)"
    else:
        daemon_line = "yes" if daemon and all(daemon) else "no"
    lines = [f"oss doctor report (paths shown as ~ or <path>; no tokens, keys or message text)",
             f"oss: {__version__}",
             f"python: {platform.python_version()}",
             f"os: {platform.system()} {platform.release()} {platform.machine()}",
             f"oss home: {paths.home()}",
             "harnesses on PATH:"]
    for name, mod in sorted(registry().items()):
        exe, ver = version_of(mod.binary()[0], mod.binary()[1])
        lines.append(f"  {name}: " + (f"found ({ver or 'version unknown'})" if exe else "not found"))
    lines.append(f"agents joined: {len(names)}")
    lines.append(f"daemon reachable: {daemon_line}")
    for i, n in enumerate(names, 1):
        bad = [c for c, ok, _ in results[n] if ok is False]
        lines.append(f"  agent {i}: " + ("green" if not bad else f"{len(bad)} failing: " + ", ".join(bad)))
    if failed:
        i, c, d = failed[-1]
        lines.append(f"last error: agent {i}, {c}: {d}")
    else:
        lines.append("last error: none" + ("" if names else " (no agents joined; run `oss join`)"))
    lines.append("result: " + ("healthy" if not failed else f"{len(failed)} check(s) failed"))
    return [scrub(x) for x in lines], (1 if failed else 0)


def run(out=None):
    lines, rc = build()
    print("\n".join(lines), file=out or sys.stdout)
    return rc

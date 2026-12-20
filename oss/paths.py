"""Where things live. OSS_HOME (default ~/.oss) holds everything the installer owns; tests point it at a temp dir."""
import json, os
from pathlib import Path


def home():
    return Path(os.path.expanduser(os.environ.get("OSS_HOME") or "~/.oss"))


def home_forms(extra_homes=()):
    """Every spelling of the user's home that may show up in a path: $HOME as set, its expanduser form, its realpath (macOS /private/var), and any
    extra (a harness's own home). Longest first; "/" and empty are never a base."""
    forms = {os.path.expanduser("~")}
    try:
        forms.add(str(Path.home()))
        forms.add(str(Path.home().resolve()))
    except (OSError, RuntimeError):   # HOME unset and no passwd entry
        pass
    forms.update(str(h) for h in extra_homes if h)
    return sorted((f for f in forms if f and f != "/" and f != "~"), key=len, reverse=True)


def display_bases(extra_homes=()):
    """[(absolute prefix, label)], longest first: OSS_HOME as ~/.oss or $OSS_HOME, then every spelling of HOME as ~."""
    oss = str(home())
    bases = [(oss, "~/.oss" if oss == os.path.expanduser("~/.oss") else "$OSS_HOME")] if oss and oss != "/" else []
    bases += [(h, "~") for h in home_forms(extra_homes)]
    return sorted(bases, key=lambda b: -len(b[0]))


def display_path(p, typed=None, user_home=None):
    """A path as a user would type it, for messages: `typed` (what they gave) if there is one, else p. A path under OSS_HOME shows as ~/.oss/... or
    $OSS_HOME/..., one under HOME as ~/...; anything else is returned as it is. Never resolves, never touches the disk."""
    s = str(typed if typed is not None else p)
    for base, label in display_bases((user_home,) if user_home else ()):
        if s == base or s.startswith(base.rstrip("/") + "/"):
            return label + s[len(base):]
    return s


def agent_dir(name):
    return home() / "agents" / name


def shim_path():
    return home() / "bin" / "oss-shim"


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def global_config():
    return read_json(home() / "config.json", {}) or {}


NO_DAEMON_CONFIG = ("oss: no daemon config yet: bridged.json is created by the installer (curl … | sh, or `oss join --code XXXX` once available). "
                    "Pass --daemon-config PATH once (it is remembered in ~/.oss/config.json) or set OSS_DAEMON_CONFIG.")


def daemon_config_path(explicit=None):
    """The daemon's bridged.json: --daemon-config, then $OSS_DAEMON_CONFIG, then ~/.oss/config.json."""
    typed = explicit or os.environ.get("OSS_DAEMON_CONFIG") or global_config().get("daemon_config")
    if not typed:
        raise SystemExit(NO_DAEMON_CONFIG)
    p = Path(os.path.expanduser(typed)).resolve()
    if not p.is_file():
        raise SystemExit(f"oss: daemon config {display_path(typed)} not found")   # as typed (or ~/...), never the resolved absolute path (GRM-135)
    return p

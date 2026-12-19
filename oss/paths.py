"""Where things live. OSS_HOME (default ~/.oss) holds everything the installer owns; tests point it at a temp dir."""
import json, os
from pathlib import Path


def home():
    return Path(os.path.expanduser(os.environ.get("OSS_HOME") or "~/.oss"))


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
    p = explicit or os.environ.get("OSS_DAEMON_CONFIG") or global_config().get("daemon_config")
    if not p:
        raise SystemExit(NO_DAEMON_CONFIG)
    p = Path(os.path.expanduser(p)).resolve()
    if not p.is_file():
        raise SystemExit(f"oss: daemon config {p} not found")
    return p

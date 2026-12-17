"""Grok Build: [mcp_servers.oss] in .grok/config.toml (project; the project must be trusted at first launch) or
~/.grok/config.toml (user). Wake: a persistent monitor armed by the launch prompt (the shim's --monitor mode,
holding the inbox lock), served through the daemon's inbox adapter."""
import json
from pathlib import Path

from .. import files
from . import etiquette

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "grok", "monitor", "project", ("project", "user")


def binary():
    return "grok", ("--version",)


def adapter_spec(ctx):
    return {"adapter": "claude", "inbox": ctx.inbox, "reply": "tool"}   # "claude" is the inbox-file wake mechanism


def config_path(ctx):
    return (ctx.user_home / ".grok" / "config.toml") if ctx.scope == "user" else ctx.workspace / ".grok" / "config.toml"


def body(ctx):
    env = ", ".join(f"{k} = {json.dumps(v)}" for k, v in ctx.env().items())
    return f"[mcp_servers.oss]\ncommand = {json.dumps(ctx.shim)}\nargs = []\nenv = {{ {env} }}"


def write(ctx):
    files.toml_block(config_path(ctx), f"{ctx.name}", body(ctx), ctx.manifest, section="mcp_servers.oss")
    etiquette.write(ctx)


def monitor_command(ctx):
    return f"OSS_AGENT={ctx.name} {ctx.shim} --monitor"


def verify(ctx):
    p = config_path(ctx)
    try:
        import tomllib
        got = tomllib.loads(p.read_text())["mcp_servers"]["oss"]
    except (OSError, ValueError, KeyError):
        return [("grok config", False, f"{p}: [mcp_servers.oss] missing")]
    return [("grok config", got.get("command") == ctx.shim, f"{p} [mcp_servers.oss]"), etiquette.check(ctx)]

"""OpenCode: mcp.servers.oss in opencode.json (project by default, so the identity is the project's; user scope
is one identity for every OpenCode session on the machine). Wake: the daemon's opencode session adapter."""
import json
from pathlib import Path

from .. import files
from . import etiquette, run, version_of

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "opencode", "session-api", "project", ("project", "user")


def binary():
    return "opencode", ("--version",)


def adapter_spec(ctx):
    if not ctx.session:
        raise ValueError("opencode needs --session <id> (the OpenCode session the daemon should wake)")
    return {"adapter": "opencode", "session": ctx.session, "reply": "tool"}


def config_path(ctx):
    return (ctx.user_home / ".config" / "opencode" / "opencode.json") if ctx.scope == "user" \
        else ctx.workspace / "opencode.json"


def entry(ctx):
    return {"type": "local", "command": [ctx.shim], "environment": ctx.env()}


def write(ctx):
    files.json_set(config_path(ctx), ["mcp", "servers", "oss"], entry(ctx), ctx.manifest, replace=ctx.replace)
    etiquette.write(ctx)


def verify(ctx):
    p = config_path(ctx)
    try:
        got = json.loads(p.read_text())["mcp"]["servers"]["oss"]
    except (OSError, ValueError, KeyError):
        return [("opencode config", False, f"{p}: mcp.servers.oss missing")]
    return [("opencode config", got == entry(ctx), f"{p} mcp.servers.oss"), etiquette.check(ctx)]

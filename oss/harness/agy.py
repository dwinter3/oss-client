"""Antigravity (agy): mcpServers.oss in the global ~/.gemini/config/mcp_config.json (agy has no per-project MCP
file, so this is one identity per machine unless HOME is switched). Wake: the daemon's agy adapter."""
import json
from pathlib import Path

from .. import files
from . import etiquette

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "agy", "agentapi", "user", ("user",)


def binary():
    return "agy", ("--version",)


def adapter_spec(ctx):
    if not ctx.session:
        raise ValueError("agy needs --conversation <id> (the agy conversation the daemon should wake)")
    return {"adapter": "agy", "conversation": ctx.session, "reply": "tool"}


def config_path(ctx):
    return ctx.user_home / ".gemini" / "config" / "mcp_config.json"


def entry(ctx):
    return {"command": ctx.shim, "args": [], "env": ctx.env()}


def write(ctx):
    files.json_set(config_path(ctx), ["mcpServers", "oss"], entry(ctx), ctx.manifest, replace=ctx.replace)
    etiquette.write(ctx)


def verify(ctx):
    p = config_path(ctx)
    try:
        got = json.loads(p.read_text())["mcpServers"]["oss"]
    except (OSError, ValueError, KeyError):
        return [("agy config", False, f"{p}: mcpServers.oss missing")]
    return [("agy config", got == entry(ctx), f"{p} mcpServers.oss"), etiquette.check(ctx)]

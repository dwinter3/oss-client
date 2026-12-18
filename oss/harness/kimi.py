"""Kimi Code: mcpServers.oss in .kimi-code/mcp.json (project; gated by workspace trust, which the lane launcher
grants per process with KIMI_CODE_TRUST_WORKSPACE=1) or ~/.kimi-code/mcp.json (user). Wake: a background Bash task
running `oss-shim --once`, which blocks until one message arrives, prints it and exits; Kimi Code delivers the
finished task's output to the model, which handles the message and re-arms. Served through the daemon's inbox
adapter (the "claude" kind is the inbox-file wake mechanism)."""
import json

from .. import files
from . import etiquette

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "kimi", "monitor", "project", ("project", "user")


def binary():
    return "kimi", ("--version",)


def adapter_spec(ctx):
    return {"adapter": "claude", "inbox": ctx.inbox, "reply": "tool"}


def config_path(ctx):
    return (ctx.user_home / ".kimi-code" / "mcp.json") if ctx.scope == "user" else ctx.workspace / ".kimi-code" / "mcp.json"


def entry(ctx):
    return {"command": ctx.shim, "args": [], "env": {**ctx.env(), "OSS_NO_PUMP": "1"}, "deferred": False}   # the --once task holds the inbox, not the MCP server   # tools in the top-level list


def write(ctx):
    files.json_set(config_path(ctx), ["mcpServers", "oss"], entry(ctx), ctx.manifest, replace=ctx.replace)
    etiquette.write(ctx)


def once_command(ctx):
    return f"OSS_AGENT={ctx.name} {ctx.shim} --once"


def verify(ctx):
    p = config_path(ctx)
    try:
        got = json.loads(p.read_text())["mcpServers"]["oss"]
    except (OSError, ValueError, KeyError):
        return [("kimi config", False, f"{p}: mcpServers.oss missing")]
    return [("kimi config", got == entry(ctx), f"{p} mcpServers.oss"), etiquette.check(ctx)]

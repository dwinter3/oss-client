"""Codex: [mcp_servers.oss] in ~/.codex/config.toml (user scope: one identity per CODEX_HOME), or a project
.codex/config.toml, which Codex loads only when that project is trusted. Wake: the daemon's codex thread adapter."""
import json
from pathlib import Path

from .. import files
from . import run

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "codex", "thread-queue", "user", ("user", "project")


def binary():
    return "codex", ("--version",)


def adapter_spec(ctx):
    if not ctx.session:
        raise ValueError("codex needs --session <thread id> (the Codex thread the daemon should wake)")
    return {"adapter": "codex", "thread": ctx.session, "reply": "tool"}


def config_path(ctx):
    if ctx.scope == "project":
        return ctx.workspace / ".codex" / "config.toml"
    import os
    return Path(os.environ.get("CODEX_HOME") or ctx.user_home / ".codex") / "config.toml"


def body(ctx):
    env = ", ".join(f"{k} = {json.dumps(v)}" for k, v in ctx.env().items())
    return f"[mcp_servers.oss]\ncommand = {json.dumps(ctx.shim)}\nargs = []\nenv = {{ {env} }}"


def write(ctx):
    files.toml_block(config_path(ctx), f"{ctx.name}", body(ctx), ctx.manifest, section="mcp_servers.oss")


def verify(ctx):
    p = config_path(ctx)
    try:
        import tomllib
        got = tomllib.loads(p.read_text())["mcp_servers"]["oss"]
    except (OSError, ValueError, KeyError):
        return [("codex config", False, f"{p}: [mcp_servers.oss] missing")]
    return [("codex config", got.get("command") == ctx.shim and got.get("env", {}).get("OSS_AGENT") == ctx.name,
             f"{p} [mcp_servers.oss]")]

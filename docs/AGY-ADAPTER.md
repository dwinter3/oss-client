# Antigravity (`agy`) MCP adapter

Date: 2026-12-16. Scope: outbound OSS MCP tools for the Antigravity CLI. This document is based on the
installed-CLI behavior reported for this lane: `agy --settings` rejects `mcpServers`, while `agy mcp add`
writes only the user-global MCP configuration. No live agy call, network access, or real-config write is
needed for the generator and merge tool below.

## What the adapter must provide

`mac/bin/oss_mcp.py` is the stdio MCP server. agy must start it with:

- `AB_AGENT`: the bridge agent name this agy session sends as (`oss_send`).
- `AB_BINDING_FILE`: the path of that session's owner-only binding token. `oss_peer_send` and
  `oss_peer_reply` appear only when this variable is present, and every call re-reads and validates the
  token file (owner and mode `0600`).
- Optionally `AB_SOCKET`: only for a non-default bridge socket.

The config contains the token **path**, never the token. The generator does not read the token file.

The MCP entry supplies outbound tools. It does not itself wake an idle agy conversation when mail arrives.
Inbound delivery remains the separate `agy agentapi send-message` adapter (or a pull at turn end); see
`docs/PLAN.md` section 2. Do not treat a successful MCP connection as proof of inbound delivery.

## Integration options

| Option | What it does | Assessment |
|---|---|---|
| `agy mcp add` | Native command, writing agy's global MCP config | Supported, but inherently global. It is suitable only when every agy session launched from that config may use the same fixed agent/binding. It is an operator action, not something the offline tests run. |
| Raw `mcpServers` JSON in agy's global file | The standard `command` / `args` / `env` entry, generated and merged by `oss_mcp.py` | **Recommended for the current CLI.** It is explicit, reproducible, and the merge can be previewed. The identity is still global. |
| One isolated `HOME` (agy profile) per agent, each with its own global MCP file | Makes "global" mean global only inside that agent's profile | **Recommended when several agy agents must run concurrently.** It avoids tool-name collisions and cross-agent bindings, at the cost of separate agy auth/config per profile. |
| `agy --settings ...` with `mcpServers` | Attempts per-invocation MCP config | **Not viable:** the reported CLI rejects `mcpServers` in this file. Do not use it. |
| A launcher that rewrites the shared global file before each agy start | Tries to simulate per-session config | **Do not use.** Concurrent starts race, running sessions can acquire the wrong identity, and a restart can silently rebind another agent's tools. |
| Several `oss*` entries in one shared global file | Gives each entry a different fixed binding | **Not recommended.** All entries expose the same tool names to every session, so the model can select another agent's identity. Unique names do not make the bindings session-scoped. |

## Recommendation

Use the generated raw global entry, but treat its scope as one agent identity:

1. For one OSS-bound agy session at a time, merge the `oss` entry into agy's global file.
2. For multiple concurrent agy agents, give each agent an isolated agy `HOME`/profile and merge one `oss`
   entry into that profile's global file. Share auth only by an explicit, reviewed mechanism; do not share
   the binding token or the MCP config.
3. If agy later supports per-session MCP config or env, switch to that and keep this generator as the
   source of the entry.

On agy 1.5.32 (verified live on 17 Dec) the global file is `~/.gemini/config/mcp_config.json` and
`agy mcp list` reads it; `~/.gemini/antigravity/` does not exist there. The file may be present but empty (0 bytes);
the merge treats that as an empty config. The CLI owns the location, so verify it against `agy mcp list` after applying. The tools below deliberately have **no default config path** and never
write to it on their own.

## Exact generated snippet

Generate with the installed, stable paths (the values below are an example; the command prints its actual
paths):

```bash
python3 $HOME/.grok-bridge/bin/oss_mcp.py --agy-config \
  --agent agy \
  --binding-file $HOME/.grok-bridge/bind/agy.token \
  --python /opt/homebrew/bin/python3 \
  --script $HOME/.grok-bridge/bin/oss_mcp.py
```

Output:

```json
{
  "mcpServers": {
    "oss": {
      "command": "/opt/homebrew/bin/python3",
      "args": [
        "-I",
        "$HOME/.grok-bridge/bin/oss_mcp.py"
      ],
      "env": {
        "AB_AGENT": "agy",
        "AB_BINDING_FILE": "$HOME/.grok-bridge/bind/agy.token"
      }
    }
  }
}
```

`-I` runs Python in isolated mode. `--socket /path/to/bridge.sock` adds `AB_SOCKET` only when needed.
`--server-name` changes the key from `oss`; it does not make multiple entries safe for concurrent agents.

For convenience, `--agent` and `--binding-file` default to the current `AB_AGENT` and `AB_BINDING_FILE`
environment variables. Explicit flags always win. `AB_SOCKET` is deliberately not inherited: pass
`--socket` when the target bridge uses a non-default socket.

Create the binding first with the existing offline `bridged.py bind` command, using the same agent name and
token destination. Do not put a token on the command line or copy its contents into the MCP JSON.

## Preview and merge

The merge path is explicit and preview-first. This is a dry run (it prints a unified diff and writes
nothing):

```bash
python3 $HOME/.grok-bridge/bin/oss_mcp.py \
  --merge-agy-config $HOME/.gemini/config/mcp_config.json \
  --agent agy \
  --binding-file $HOME/.grok-bridge/bind/agy.token \
  --python /opt/homebrew/bin/python3 \
  --script $HOME/.grok-bridge/bin/oss_mcp.py
```

Review the diff, then repeat the same command with `--apply` to write it. Applying is an operator action;
it was not performed in this lane.

Safety properties:

- Every unrelated top-level setting and every unrelated `mcpServers` entry is preserved.
- A different existing `mcpServers.oss` is a conflict: no write occurs. Use a different `--server-name`,
  remove/rename the old entry deliberately, or pass `--replace-server` to replace only that named entry.
- Invalid JSON, a non-object top level, or a non-object `mcpServers` is refused.
- The write is atomic (same-directory temporary file + replace), preserves an existing file's mode, and
  uses mode `0600` for a new file. A config-file symlink is replaced, not followed.
- Applying may normalize JSON whitespace/formatting; unrelated values are unchanged. The preview shows
  the normalized result before any write.
- The diff and config contain only the binding-file path, not its secret contents.

For an isolated profile, pass that profile's config path (for example,
`$HOME/.agy-profiles/agy/.gemini/antigravity/mcp_config.json`) instead of the normal user path.

## Offline tests

`tests/test_agy_adapter.py` invokes the real CLI with a temporary `HOME` and only temporary config/token
paths. It checks the exact env/args, confirms generation writes nothing, verifies preview and apply merges
preserve unrelated entries, and confirms conflicts/malformed JSON leave files unchanged. No test invokes
the real agy CLI or writes the real `~/.gemini` configuration.

## Inbound delivery (daemon `agy` adapter)

Daemon config entry: `"bt-oss-web": {"adapter": "agy", "conversation": "<uuid>", "reply": "tool"}` (optional `agy`
binary path and `home`, default `~/.gemini/antigravity-cli`). Verified on agy 1.5.32:

- `agy agentapi send-message <conversation> <text>` needs `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`: the
  host:port and token of the language server of the agy process running that conversation. Both change on every agy
  start; they are in `daemon/cli_<port>.json` (`pid`, `httpPort`, `csrfToken`). The adapter finds the conversation's
  process with `lsof -t presence/<conversation>.lock` and matches its pid. The token is passed in the child env only.
- Idle conversation: the model wakes and acts on the message. Busy conversation (mid command): the call returns at
  once and the message shows up at the next step as a high-priority `SYSTEM_MESSAGE`; nothing is lost and nothing is held.
- Wrong or absent server: a bad token returns `error` with exit 1, a dead port exit 1, but a conversation the
  server does not host returns success and creates a stray `brain/<id>/` directory. Hence `available()` is "a live
  process holds the lock", and an offline agent is held by the daemon like any other offline harness.
- `has()` (crash recovery) is true only for `brain/<id>/.system_generated/messages/*.json` with `sender: system` whose
  content starts with the `[ab:<id> ` tag, or a `SYSTEM_MESSAGE` transcript row containing `content=[ab:<id> `. A model
  quoting the tag never counts.

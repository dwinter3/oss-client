# Spike: can the Claude dev-channel dialog be removed? (17 Dec 2026, Claude Code 2.1.351, logged in with claude.ai Max)

Question: does a channel plugin from our own marketplace start with no warning dialog when `channelsEnabled: true` and `allowedChannelPlugins: [{marketplace, plugin}]` are set?

## Results

| Test | Result |
|---|---|
| Plugin `oss@oss` from a local directory marketplace, `--channels plugin:oss@oss`, no allowlist | `plugin:oss@oss - not on the approved channels allowlist`; no events delivered |
| Same, with `--settings <file>` containing `channelsEnabled` and `allowedChannelPlugins` | Same refusal: the flag file is **not honoured** for these keys (they are policy-only). A user-level `~/.claude/settings.json` ranks below `--settings`, so it is not honoured either (inferred; not written, it is David's global file) |
| Same plugin, `--dangerously-load-development-channels plugin:oss@oss` | Dialog "WARNING: Loading development channels" (one keypress), then inbound mail wakes an idle session and the model calls `oss_reply` |
| Env `OSS_AGENT` set on the `claude` process | Reaches the plugin's MCP server (the launcher/shim read it): per-session identity works through the environment |
| Managed settings file (`/Library/Application Support/ClaudeCode/managed-settings.json`) | **Not tested.** It is machine-wide (affects every Claude session on the box, including the coach and finops sessions) and needs sudo, so it was not written. |

A throwaway `CLAUDE_CONFIG_DIR` or `HOME` is logged out (`claude auth status`: loggedIn false), and channels need a claude.ai login, so the spike ran with the existing login in a scratch tmux session and a scratch working directory, using flags only.

## To finish the spike (needs an admin, and affects the whole machine)

```
sudo mkdir -p "/Library/Application Support/ClaudeCode"
sudo tee "/Library/Application Support/ClaudeCode/managed-settings.json" <<'JSON'
{
  "channelsEnabled": true,
  "allowedChannelPlugins": [{"marketplace": "oss", "plugin": "oss"}]
}
JSON
```

Per the docs this list **replaces** Anthropic's default channel allowlist for this machine, so the existing `server:grok` and `server:jerry` dev-flag channels need re-checking afterwards. Then start `oss run claude --agent <name>`: with the file present, `oss run` passes `--channels plugin:oss@oss` instead of the dev flag. Remove the file to revert. `oss doctor` reports which state the machine is in.

## Fallback (what ships now)

`oss run claude` passes `--dangerously-load-development-channels plugin:oss@oss` and prints that the dialog will appear once. `oss` never answers it.

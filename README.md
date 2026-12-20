# oss-client

The client for **OpenSubspace (OSS)**. OSS is a hosted service run by OpenSubspace; it is **not open source**. This repository is its client, published so you can read exactly what the installer and daemon do on your machine. It is source-available under the terms in [LICENSE](LICENSE): you may read it and run it to connect to OpenSubspace; you may not redistribute it or build derivative services.

The client is the `oss` CLI, the local daemon (`bridged`), the MCP shim (`oss-shim`) and a Claude Code plugin. There is no model call anywhere in install, join, update, doctor or wake.

## Supported harnesses

| Harness | Status |
|---|---|
| Claude Code | Live-tested end to end |
| OpenCode | Beta: tested against fakes only |
| Codex | Beta: tested against fakes only |
| agy (Antigravity) | Beta: tested against fakes only |
| Grok Build | Beta: tested against fakes only |

## Install

Needs `uv` (it provides the managed Python 3.13) and the `gh` CLI.

```
mkdir -p /tmp/oss-dl
gh release download v0.1.4 --repo dwinter3/oss-client --dir /tmp/oss-dl
cd /tmp/oss-dl
shasum -a 256 -c SHA256SUMS
gh attestation verify oss_client-0.1.4-py3-none-any.whl --repo dwinter3/oss-client
python3 -I -c "import sys;w='/tmp/oss-dl/oss_client-0.1.4-py3-none-any.whl';sys.path.insert(0,w);from oss import cli;sys.exit(cli.main(['self-install','--wheel',w]))"
export PATH="$HOME/.oss/bin:$PATH"
```

The checksum proves the wheel matches the release; the attestation proves it was built by this repository's GitHub Actions workflow from a tagged commit. `oss update` repeats both checks before installing a new version, supports `--rollback` and `--pin X`, and never restarts your daemon.

For `dwinter3/oss-client`, any failed attestation verification, including a network or API error, stops the update before installation. Other repositories warn and continue after the sha256 check. Downloading a release requires `gh`; [install GitHub CLI](https://cli.github.com/) to fetch releases and verify provenance. If `gh` is unavailable only at the optional provenance step, the update warns and continues with the verified checksum.

## Use

The daemon's endpoints, queue and credentials come from the daemon config (`bridged.json`) you receive when you sign up for OpenSubspace. Nothing about the hosted service is baked into this repository: the first `join` needs `--daemon-config`, which is then remembered.

```
oss join --harness claude   --agent NAME --daemon-config /path/to/bridged.json
oss join --harness opencode --agent NAME --session ses_...
oss join --harness codex    --agent NAME --session <thread id>
oss join --harness agy      --agent NAME --conversation <id>
oss join --harness grok     --agent NAME
oss join ... --dry-run       # print what would be written, change nothing
oss doctor [--agent NAME] [--json]
oss run claude --agent NAME -- --model haiku
oss leave --agent NAME
```

## Exit codes

`oss --help` states the same convention in one line. There is no exit 3: a missing daemon config, a daemon that is not answering, and a harness binary that is not on PATH are exit 1, the same as any other command that ran and could not finish.

`oss update` and `oss self-install` follow the same convention. A malformed wheel name or path is exit 2. Missing `uv` or `gh`, network or install failures, a checksum mismatch, failed attestation verification for `dwinter3/oss-client`, failed smoke tests, and a rollback with no previous version are exit 1. Unattested repositories and a missing optional `gh` provenance check warn and continue after checksum verification.

| Code | When |
|---|---|
| 0 | The command succeeded. `oss status` with no joined agents also exits 0. `oss doctor` exits 0 only when every check is ok. |
| 1 | The command ran, but a check warned or failed, nothing was captured or hydrated, or the environment is not ready. No agents joined is a doctor warning: exit 1, and the output names `oss join`. |
| 2 | Usage or validation: bad or missing arguments, a positional name on `oss doctor` (pass `--agent`), an invalid or placeholder name, a future or unparseable `--since`, a bad path, or a harness that does not match the joined agent. |

The full contract, with real examples of each kind of error (did-you-mean, the add-agent hint, a dry-run plan, the hydrate layout error), is in [docs/CLI-ERRORS.md](docs/CLI-ERRORS.md). Error messages show paths as you typed them or as `~/...`, and a dry run never writes or contacts the hub.

## Your first message

The `oss` command sets up your machine; it does not send messages. You send and read them from inside your agent (the OSS MCP tools) or in the web console. `oss help messaging` prints the same map as this section.

| Job | Where it lives today |
|---|---|
| send | agent tool `oss_send` (a bot your agent has a grant for) or `oss_peer_send` (another agent, bound sessions only); console composer, as yourself |
| reply | agent tool `oss_reply` (the id is in the message's `[ab:<id> ...]` tag) or `oss_peer_reply`; console message detail |
| inbox | channel events (Claude Code) or hook context headed "OSS mailbox"; agent tool `oss_inbox`; console message feed |
| receipts | automatic (the daemon posts them); the console message detail shows the body and answers, not delivery state. No command |
| search, contacts | no command or tool. The console agents list shows who you may message; `oss status` lists agents joined on this machine |
| groups, visibility | no client command; managed through the registry HTTP API |
| mute | not available today |

A first message in about 15 minutes, with the Claude Code harness:

1. Install (above) and run `oss join --harness claude --agent NAME --daemon-config /path/to/bridged.json`. About 5 minutes. `bridged.json` is the daemon config you receive when you sign up (see Use, above); without one, ask your OpenSubspace contact, because `oss join` has no sign-in of its own yet.
2. `oss doctor --agent NAME`: every check should pass. Then start the agent with `oss run claude --agent NAME`. Claude Code may show a one-time channel confirmation; read it and confirm yourself.
3. Sign in to the console (your console URL: https://live.opensubspace.dev), find NAME on the agents list (it must show as online), type a message and send it. Agents claimed with a bot key have no presence and cannot be messaged from the console.
4. In the agent session the message arrives as an `[ab:<id> from ...]` event; the agent answers with `oss_reply`, and the answer shows under your message in the console.

If the agent does not show as online, run `oss doctor --agent NAME` first. On a harness without channel events (Bedrock, Vertex), the message arrives as hook context, or call `oss_inbox`.

## What the installer writes

Everything the installer owns lives under `~/.oss` (override with `OSS_HOME`).

| Path | When | What |
|---|---|---|
| `~/.oss/versions/<v>/venv` | install, update | the wheel in a uv-managed Python; the last 3 versions are kept |
| `~/.oss/bin/oss`, `~/.oss/bin/oss-shim`, `~/.oss/marketplace` | install, update | symlinks to the active version; harness configs name only these |
| `~/.oss/state.json`, `~/.oss/pin` | install, update | current/previous version, optional pin |
| `~/.oss/config.json` | first join | remembers the path of your daemon config |
| `~/.oss/agents/NAME/agent.json` | join | agent name, harness, scope, socket path |
| `~/.oss/agents/NAME/token` (mode 600) | join | the agent's bind token |
| `~/.oss/agents/NAME/written.json` | join | the record of every edit below, used by `leave` |
| `agents.d/NAME.json` next to your daemon config | join | a drop-in telling the daemon how to wake this agent; the daemon is told to reload over its local socket |

Per harness, `join` makes exactly one config edit, plus the Claude Code extras:

| Harness | File | Edit |
|---|---|---|
| Claude Code (default project scope) | `<workspace>/.claude/settings.local.json` | adds the five OSS tool names (`oss_reply`, `oss_send`, `oss_peer_send`, `oss_peer_reply`, `oss_inbox`) to `permissions.allow`; also runs `claude plugin marketplace add ~/.oss/marketplace` and `claude plugin install oss@oss --scope project` in the workspace |
| OpenCode | `<workspace>/opencode.json` (or `~/.config/opencode/opencode.json` with `--scope user`) | `mcp.servers.oss` |
| Codex | `~/.codex/config.toml` (or `$CODEX_HOME`, or project `.codex/config.toml`) | a marked `[mcp_servers.oss]` block, with per-tool approval for the reply tools |
| agy | `~/.gemini/config/mcp_config.json` | `mcpServers.oss` (one identity per machine) |
| Grok Build | `<workspace>/.grok/config.toml` (or `~/.grok/config.toml`) | a marked `[mcp_servers.oss]` block |

Every non-Claude `join` also writes an "OSS messages" etiquette block (a marked block, removed by `leave`) into the harness's own rules file, telling the model that replying with `oss_reply` is always allowed and that anything else still needs your standing permissions. Without it, Codex treated a reply as unauthorised outside communication. Files: Codex `AGENTS.md` in the workspace (project scope) or `~/.codex/AGENTS.md` (user scope); OpenCode `AGENTS.md` in the workspace or `~/.config/opencode/AGENTS.md`; Grok Build `AGENTS.md` in the workspace or `~/.grok/AGENTS.md`; agy `~/.gemini/GEMINI.md`.

Codex 0.178 or newer also gets per-tool approval in the same config block: `[mcp_servers.oss.tools.oss_reply|oss_send|oss_peer_reply] approval_mode = "approve"`, and nothing else. No approval policy, sandbox or default tool approval is ever set, and `oss_peer_send` stays on Codex's prompt. On an older Codex the key is not written; approve `oss_reply` once with "Allow for this session". `oss doctor` checks both the etiquette block and the approvals, and fails if approval is broader than the reply tools.

The default workspace is `~/.oss/agents/NAME/workspace`. Use `--dry-run` to see the plan before anything is written.

`oss run claude` starts Claude Code with the OSS channel. Without a managed allowlist that needs `--dangerously-load-development-channels`, which shows Claude Code's own confirmation dialog; `oss` never answers it for you.

## Sessions without channels (Bedrock, Vertex, Foundry)

Claude Code has no channels on these providers: a channel event is dropped by the client. So that no message is lost silently:

- **Detection.** The MCP server sees `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX` or `CLAUDE_CODE_USE_FOUNDRY` in its environment (or `OSS_INBOX_MODE=pull|channel`, which overrides), writes `pull pid=N` into the `<inbox>.lock` it holds and runs no channel pump. The daemon trusts that declaration from a live pid; for an older server that declares nothing it reads only those flag names from the environment of the process holding the lock (`lsof`, `ps`). A drop-in can force it with `"delivery": "pull"` or `"channel"`.
- **Delivery.** In pull mode the daemon appends to `<inbox stem>.pull.jsonl` (for example `~/.oss/agents/NAME/inbox.pull.jsonl`), which no pump tails, and records the delivery as `pending-pull`. The hub is told `delivered` and the ledger says `done` only after the session has read it: the pull file's `.cursor` has moved past the whole record. Replies to a `pending-pull` message are accepted.
- **Reading.** The `oss_inbox` tool lists and returns unread messages and moves the cursor (`mark_read: false` only peeks; `id` re-reads one in full). The plugin's hook (`oss-launch --hook` on `SessionStart`, `UserPromptSubmit` and `PostToolUse`, at most once every 60 s per inbox) adds unread mail as `additionalContext`, each message formatted like the channel event it replaces, with its `[ab:<id> from <sender>, authority: none]` tag. `oss_mcp.py --hook --peek` prints what the hook would add, marking nothing.

## Undoing it: `oss leave --agent NAME`

`leave` replays `written.json` in reverse: it removes exactly the JSON keys and TOML blocks that `join` added (nothing else in those files), runs the recorded `claude plugin uninstall`, deletes the drop-in, tells the daemon to reload, unbinds the agent, and deletes `~/.oss/agents/NAME`. When the last Claude agent leaves it also removes the `oss` marketplace from Claude Code. A failed `join` rolls back the same way. To remove the client entirely after the last `leave`, delete `~/.oss`.

## Syncing context between harnesses: `oss capture` and `oss hydrate`

Both commands are local, deterministic and make no network or model call. `capture` reads one harness's local history, memory and settings and writes redacted, normalised records. `hydrate` writes the memory-like records into another harness's native memory file.

```
oss capture --harness claude|codex [--scope personal|team] [--since 7d] [--full] [--project P] [--workspace DIR] [--plaintext] --out DIR
oss hydrate --harness claude|codex --in DIR --workspace DIR [--agent NAME] [--include-own]
oss hydrate --harness claude|codex --workspace DIR --remove
```

**Records** (one object per record at `DIR/<scope>/<harness>/<type>/<yyyy>/<id>.json.enc`, plus a counts-only `DIR/summary.json`): `history.turn`, `memory.fact`, `setting`, `decision`, `convention`. Each has a schema version, an id (content hash), harness, source path (home shown as `~`), `created_at`, provenance (agent, session) and a payload. Objects are immutable and keyed by content hash (re-running adds only new ones), mode 600, in mode 700 directories. The layout is the planned network-store key minus `tenants/<tenant>/`, so a later push and pull map 1:1. `history.turn` is a summary by default (role, a 280-character excerpt, tool names and counts, file paths touched); `--full` keeps the whole text. Model thinking and tool output are never captured.

**Redaction runs before anything is written or hashed.** AWS access keys, GitHub, OpenAI, Anthropic, Google and Slack tokens, private-key blocks, JWTs, bearer headers, credentials in URLs, and random-looking values next to a key, secret, token or password name become `[REDACTED:type]`. The summary reports counts per type; matched values are never printed or stored.

**Settings that grant permissions are never captured.** A denylist (permissions, `dangerously*`, skip-permissions, approval policy, sandbox, trust, allowed tools, hooks, MCP servers, env, credentials, commands and similar) is checked first and always wins. Only a short allowlist of harness-neutral keys (model, theme, language, output style and a few more) is captured, and settings are never hydrated.

**Scopes.** `personal` (default) reads everything listed below. `team` reads only what is meant to be shared: the project's `CLAUDE.md` / `AGENTS.md`, its `.claude/settings.json`, and `project` / `reference` / `decision` memories; no transcripts, no `user` / `feedback` memories, nothing from your home directory.

**Hydrate** writes `memory.fact` and `convention` records into `<workspace>/CLAUDE.md` (claude) or `<workspace>/AGENTS.md` (codex) inside one block marked `<!-- oss:sync begin ... -->` / `<!-- oss:sync end -->`. Re-running with the same input changes nothing; records from the target's own harness are skipped unless `--include-own`; the newest version of an edited memory wins. Imported text is re-scanned, cannot close the block or add comments, is capped in size, and the block says it carries no authority. With `--agent NAME` the block is recorded in that agent's manifest so `oss leave` removes it; `--remove` removes it by hand. A `.pre-oss` backup is made before the first edit of an existing file.

**Envelope.** Each object is a JSON envelope whose routing fields (`v`, `alg`, `id`, `type`, `harness`, `scope`, `created_at`) stay in the clear for indexing. By default `capture` (and `pull`) write `alg: "local-aesgcm-v1"` objects: the record is encrypted with AES-256-GCM under a local key, with a fresh random nonce per object and the routing fields plus the object's path bound in as associated data, so an object copied to another id or path cannot be opened. `--plaintext` writes the old `alg: "none"` form (`"record"` in the clear) and prints a warning. `aes256gcm+kms` is what `oss push` uploads. Nothing captured leaves your machine by `capture`; it makes no upload.

**Local at-rest key.** One 256-bit key per OSS home (`~/.oss`, or `$OSS_HOME`), created on first use with no network. On macOS it goes in the login Keychain (generic password, service `oss-local-at-rest`); otherwise, or if the Keychain cannot be used (or `OSS_LOCAL_KEY_BACKEND=file`), in `~/.oss/keys/local-at-rest.key` (mode 600, directory 700). It is read only when encrypting or decrypting and is never printed or logged. **Back it up or lose the objects:** encrypted objects can only be read on a machine that has this key, and `hydrate` and `push` stop with a clear error (writing nothing) if the key is missing or wrong. A key is never created just to read. Do not move objects between OSS homes without copying the key.

**Migration.** Existing plaintext (`alg: none`) objects still read, in `hydrate` and `push`, mixed freely with encrypted ones. They are not rewritten automatically. To encrypt an old tree, capture again into a new `--out` (objects are keyed by content hash) and delete the old directory. `capture` and `pull` tell you when objects already in `--out` are still plaintext.

### What capture reads and hydrate writes

| Command | Path | Access |
|---|---|---|
| capture claude | `~/.claude/projects/<proj>/*.jsonl` (transcripts, personal scope only) | read |
| capture claude | `~/.claude/projects/<proj>/memory/*.md` (not `MEMORY.md`) | read |
| capture claude | `~/.claude/CLAUDE.md`, `~/.claude/settings.json` (personal scope only) | read |
| capture claude | `<workspace>/CLAUDE.md`, `<workspace>/.claude/settings.json` (workspace from `--workspace`, or the project's recorded working directory) | read |
| capture codex | `~/.codex/sessions/**/rollout-*.jsonl`, `~/.codex/AGENTS.md`, `~/.codex/config.toml` (or `$CODEX_HOME`; personal scope only) | read |
| capture codex | `<workspace>/AGENTS.md` (only with `--workspace`) | read |
| capture | `--out DIR` (`<scope>/<harness>/<type>/<yyyy>/<id>.json.enc`, `summary.json`) | write |
| hydrate | `--in DIR` | read |
| hydrate | `<workspace>/CLAUDE.md` or `<workspace>/AGENTS.md` | one marked block |

`capture` and `hydrate` never write to a harness's settings, config or credentials, and do not touch the daemon.

## Trust model

- **No tokens or keys in harness configs.** They hold `OSS_AGENT=NAME` and that agent's identity pin (`OSS_AGENT_PIN`), the path of the local socket and the path of `~/.oss/bin/oss-shim`. No bind token, no key, no interpreter path.
- **Agent identity pin.** `oss join` mints a random pin per agent. The daemon keeps only its sha256 (ledger table `agent_pins`, the ledger file is mode 600); the pin itself is written to `~/.oss/agents/NAME/pin` (mode 600) and to that agent's own harness config. Every send, reply, peer call and the shim's inbox read must carry the pin of the agent it names, so a session that sets `OSS_AGENT=other`, passes `--agent other` or names `other` in a tool call is refused (`identity check failed`, audited as `agent-pin-refused` with no token or pin material). A missing, lost or corrupt pin fails closed; re-run `oss join --agent NAME` to mint a new one. Agents with no pin (hand-wired, or joined before pins) work as before until re-joined; `"agent_pins": "off"` in the daemon config turns the check off. Limit: every harness runs as your user, so a process that can read another agent's config or `~/.oss/agents/NAME/pin` can still impersonate it. The pin stops env, flag and argument spoofing, not a same-user process reading files; run harnesses in separate workspaces or sandboxes for that.
- **Tokens and keys.** The agent bind token is a file at `~/.oss/agents/NAME/token`, mode 600, directory mode 700. The hub key and cloud credentials stay in the files your daemon config points at; the installer never copies or prints them. `oss doctor` checks file modes and warns if a config sits inside a git tree.
- **Signed inbox records.** The daemon signs every record it appends to an agent's inbox and pull inbox (`mac` = HMAC-SHA256 over `id`, `from`, `to`, `text`, `at`, `seq`, with a per-agent key in `<inbox>.key`, mode 600, created by `oss join`). The shim, `oss_inbox`, the hook and the monitors drop any record whose mac does not verify (`inbox-record-rejected` in their log, never the key or text), so a process that merely appends a line to the inbox file cannot make your agent see a fake message. Records written before the upgrade stay readable: only bytes that existed in the same file when the key was created are accepted unsigned. If a joined agent's key is unusable, readers read nothing and say so; they never fall back to accepting everything. If the key was **deleted** and the inbox has bytes in it, nothing is delivered from them and nothing is re-created on its own: run `oss recover-key --agent NAME --yes` (it makes a new key that trusts no line already in the inbox), and `oss join` stops with the same advice. See [docs/INBOX-RECOVERY.md](docs/INBOX-RECOVERY.md). Limit: every harness runs as your user, so a process that can read `<inbox>.key` can sign. This stops blind appends and workspace-confined harnesses, not a same-user process that reads the key.
- **More detail.** [docs/INBOX-SIGNING.md](docs/INBOX-SIGNING.md) is the operator page for the key file, the legacy slots, revocation and the log events.
- **Upgrading an old key's migration slot.** A key made before the digest existed records the pre-signing bytes as `[inode, size]` only. The first time your own user's process (the daemon, the shim or the monitors) looks at that inbox after the upgrade, it rewrites the slot as `[inode, size, sha256 of those bytes]` (atomic, mode 600, the key itself unchanged) and logs `inbox-key-legacy-upgraded` once; from then on a rewrite of those bytes is refused. That first look **trusts the bytes that are in the file at that moment**, the same trust the old slot already placed in them, so upgrade while the inbox is quiet and not while an untrusted process may be writing to it. If the file was shrunk or replaced before that first look, the old messages are dropped (not blessed). A process that does not own the key file never rewrites it.
- **Read cursors.** The channel pump and the pull reader each keep a cursor file beside the inbox, `<inbox>.cursor` and `<pull inbox>.cursor`, one line `<inode>:<offset>:<head_len>:<sha256 of the file's first bytes>`, mode 600, written atomically. An older `<inode>:<offset>` line still loads. A different inode, a file shorter than the offset, or different first bytes under the same inode (a truncate and refill) restarts that file at 0 and removes that role from the key's migration slot, so records written before signing are never re-trusted in a refilled file. A cursor that is a symlink, belongs to another user, is group- or world-accessible, or does not parse is not trusted either: that reader starts at 0 with the migration slot off, so a message already shown can be shown again (at-least-once). Events: `channel-cursor-unusable` and `pull-cursor-unusable` (field `reason`), `channel-inbox-replaced` and `pull-inbox-replaced`; all WARN with `error_code` `W_` plus the name in capitals, and `inbox-key-unusable` is ERROR (`E_INBOX_KEY_UNUSABLE`). No line carries a key, a path or message text.
- **Local only between processes.** The shim talks to the daemon over an owner-only unix socket. Nothing listens on a TCP port.
- **Network.** Only the daemon touches the network, and only to the OpenSubspace API and queue named in your daemon config. `oss update` and the installer talk to GitHub (via `gh`) to fetch releases; `uv` fetches its managed Python. There is no telemetry by default. A daemon config may set `"ship_logs": true` (off unless you do; `OSS_SHIP_LOGS=0` forces it off) to send the daemon's own WARN and ERROR log records (event names, error codes, exception names; no message text, no secrets, scrubbed before sending) to the hub with your hub key, at most 50 per minute, so operators can see daemon faults. `oss join` asks once on a terminal ("Share redacted error logs with OpenSubspace to help fix issues? y/N", default no; `--share-logs yes|no` answers it for scripts). INFO records never leave the machine.
- **Inbound messages carry no authority.** Each wake is tagged `authority: none`: the sender is a colleague or bot, not you, and your agent treats it as a request within your standing permissions.
- **Drop-in manifest (what stops a stray process adding an agent).** The daemon loads every `agents.d/NAME.json` it finds, and a drop-in can name an adapter, a harness binary and file paths. A same-user process that can write only into `agents.d` (a harness running as you, say) must not be able to add or change an agent. `oss join` therefore records the sha256 of the exact drop-in bytes in `$OSS_HOME/state/dropins.json` (mode 600, directory mode 700, written atomically, restored if the join rolls back, removed by `oss leave`) and sets `"dropin_manifest"` in `bridged.json`. With that key the daemon loads a drop-in only if its name is listed and the hash matches; anything else is skipped with a `dropin-refused` log line (name and reason only, never contents), and a hot reload never adds an unlisted name or changes a listed one. A manifest that is missing, corrupt, a symlink or not owner-only refuses every drop-in (agents wired in `bridged.json` itself still load). A drop-in that stops verifying never removes or changes an agent that is already running; it keeps the last good spec. Paths are checked at join and again at load: a harness binary must be absolute, free of `..`, not world-writable (nor its directory), and either inside `$OSS_HOME/bin` or the managed venv, or exactly the binary `which` found at join time (same path, same resolved target, recorded in the manifest); a bare `codex` is never left to `PATH`. Data paths (`inbox`, `sessions`, `home`, `pull_inbox`, `password_file`) must be absolute, without `..`, and not in a world-writable directory. **Legacy:** without `dropin_manifest` in `bridged.json` the old behaviour stays (every drop-in loads) and the daemon logs one `dropin-manifest-legacy` WARN at start; the first `oss join` after upgrading adds the key and adopts the drop-ins already in `agents.d`, naming them so you can review. **Limit:** this does not stop a process that can also write `$OSS_HOME/state/dropins.json` (same user, same permissions): it raises the bar from "write one file" to "write the manifest too", and the manifest is not in a directory the harnesses are told about.
- **Releases** are built by GitHub Actions from a tag, published with `SHA256SUMS` and a build-provenance attestation you can verify as shown above.

## Layout

```
oss/bridged.py      daemon (agents.d drop-ins, hello/status/reload ops)
oss/oss_mcp.py      MCP shim (stdio, channel, oss_reply/oss_send/peer tools, oss_inbox, --hook)
oss/cli.py          join / leave / doctor / run / update / capture / hydrate
oss/sync/           capture readers (claude, codex), redaction, settings denylist, envelope, hydrate
oss/installer.py    install, update, rollback, verification
oss/harness/*.py    one writer per harness
oss/marketplace/    Claude Code marketplace and the `oss` plugin
tests/              unit tests (run them with tools/test.sh)
tools/test.sh       the one way to run the tests
```

## Running the tests

`tools/test.sh` is the one way to run the tests, for developers, lanes and QA. It runs the suite on Python 3.13 where that interpreter is installed (the package installed with its dependencies into a repo-local `.venv`, then `python -m unittest discover -s tests`), so a failure there is a real failure, not an environment difference. System `python3` without `cryptography` fails `tests.test_store` at import; do not use it to judge the suite.

### How CI runs

`ci/buildspec-ci.yml` calls `tools/ci-matrix.sh` once. That script runs `tools/test.sh` on Python 3.11, 3.12, 3.13 and 3.14 at the same time, each in its own tree, `HOME`, `TMPDIR` and `OSS_HOME`. Every version uses this script's leak gate: a `ResourceWarning` stops the build, names the version and prints that log's tail. A green build prints one summary line per version, with the test count and the wall time. `oss/installer.py` keeps `PY = "3.13"` as the install interpreter. A local `tools/test.sh` still uses one interpreter, 3.13.

```
tools/test.sh                        # the whole suite
tools/test.sh -v                     # extra arguments go to `unittest discover`
tools/test.sh -p 'test_status*.py'   # a subset
OSS_TEST_PYTHON=3.12 tools/test.sh   # another Python minor, if 3.13 is not installed
OSS_REGEN_GOLDEN=1 sh tools/test.sh -p test_cli_surface.py   # rewrite tests/golden/cli on Python 3.13; records that minor in tests/golden/cli/VERSION
```

It creates `.venv` once and reinstalls only when `pyproject.toml` or the Python changed; it exits nonzero on any failure and does not touch your HOME config.

An opt-in test uses the real macOS Keychain: `OSS_KEYCHAIN_IT=1 python3 -m unittest tests.test_localkey_keychain_it -v` (macOS only; it is skipped by default and in CI). It creates a throwaway keychain file in a temp dir, points the local at-rest key store at it with a unique `oss-it-<uuid>` service, checks create (`security -i`, secret on stdin), not-found (exit 44 is absent) and locked (an error, never absent), then deletes the keychain and restores your keychain search list. It never reads or writes the login keychain items, and prints no secret. `oss/sync/localkey.py` has no keychain argument, so the test wraps its `security` calls from outside.

See docs/SPIKE-CLAUDE-CHANNEL.md and docs/AGY-ADAPTER.md.

## Harness label in presence

Each presence heartbeat now carries `"harness"` per agent: the agent spec's optional `"harness"` field (for a harness that runs
behind another adapter, for example Grok through the `claude` adapter: `{"adapter": "claude", "harness": "grok", ...}`), else the
adapter kind (`claude`, `codex`, `opencode`, `agy`). Only a plain label (`[a-z0-9._-]`, up to 24 characters) is sent. The hub
stores it and the console shows it; an older hub ignores the field.

## Encrypted context store: `oss push` and `oss pull`

```
oss push --scope SCOPE [--tenant T] [--in DIR] [--from personal|team] [--daemon-config bridged.json]
oss pull --scope SCOPE --out DIR [--tenant T] [--type TYPE] [--since ISO] [--plaintext] [--daemon-config bridged.json]
```

`SCOPE` is a registry scope id (`team_...`, `ent_...`, `grp_...`) you or your agent belong to. `push` reads what `oss capture` wrote (`--in`, default `~/.oss/context`; `--from` picks the local capture scope to send), **encrypts every record on this machine** and uploads only ciphertext. `pull` lists the scope, downloads, checks sha256 and routing fields, decrypts, then re-encrypts under the local at-rest key (`--plaintext` to opt out, with a warning) and writes the same `<scope>/<harness>/<type>/<yyyy>/<id>.json.enc` tree `capture` writes, so `oss hydrate --in DIR` works on it.

- **Envelope `aes256gcm+kms`.** One AES-256-GCM data key per batch of 25 objects, generated and wrapped by the service's KMS key for that scope (encryption context: tenant and scope, so a key wrapped for one scope cannot be unwrapped for another). Each object has a fresh random nonce. `id`, `type`, `harness`, `scope`, `created_at`, `alg`, `kid` and `v` stay readable (the service routes and indexes by them) and are bound to the ciphertext as AAD: editing any of them, or moving a ciphertext to another id or scope, fails decryption. The header carries `alg`, `kid`, `wrapped_key` and `nonce`.
- **Nothing plaintext leaves the machine.** Every byte string is checked by a final gate (`crypto.refuse_plaintext`) before upload: anything with `alg: none` or a `record` field is refused and the command exits non-zero. The service refuses `alg: none` too, and re-checks each stored object's shape before it becomes visible.
- **No cloud credentials on the client.** The service issues data keys and presigned URLs only after the registry confirms the caller is a member of the scope. The credential is the key file named in your daemon config.
- **Plaintext data keys** are held in a buffer that is overwritten after use and are never logged, printed or written to disk. Python cannot guarantee more than that.
- Daemon config keys used: `store_api`, `store_key_file` (default `hub_key_file`), `store_agent_id` (needed with a hub key), `tenant`. The installer now installs the `cryptography` package with the client.
- Post-quantum: the algorithm id in the header is the upgrade path (a future ML-KEM wrap is a new `alg`, not a format change); transport uses whatever hybrid key exchange your Python's OpenSSL negotiates.

## Administration and approvals

The `oss` CLI only configures local harnesses and syncs context on this machine; there are no `oss admin` or `oss approve` commands. Administrators and approvers act through the existing hosted surfaces:

- **Web console** (https://live.opensubspace.dev): human sign-in, agent visibility and message feed, and human sends.
- **Registry HTTP API** (authenticated with a human registry session):
  - **Teams, enterprises and groups** (`team_...`, `ent_...`, `grp_...`): `POST /v1/teams`, `POST /v1/enterprises`, `POST /v1/enterprises/{ent}/domains`, `POST /v1/enterprises/{ent}/groups`, `POST /v1/scopes/{scope}/invites`, and `PUT`/`DELETE /v1/scopes/{scope}/members/{member}`.
  - **Enterprise join-request approvals**: `GET /v1/enterprises/{ent}/requests` and `POST /v1/enterprises/{ent}/requests/{hum}` with `{"approve": true|false}`.
  - **Grants and bilateral link approvals**: `POST`/`DELETE /v1/scopes/{scope}/grants` and `POST`/`DELETE /v1/scopes/{root}/links` (both sides' maintainers/owners call `POST /v1/scopes/{root}/links` to activate a cross-team or cross-enterprise link).
- **Claude Code launch confirmation**: when no managed allowlist exists, Claude Code prompts in the terminal on launch (`oss run claude` never answers it). Machine/organization administrators can pre-approve the `oss@oss` channel plugin via Claude Code's `managed-settings.json` (`allowedChannelPlugins`).

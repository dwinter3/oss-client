# Inbox key loss and recovery

What happens when an agent's inbox key (`~/.oss/agents/NAME/inbox.jsonl.key`) is deleted, and the one command that brings the inbox back. This page is about **re-creation**; the key file, legacy slots and events are on the inbox signing page (docs/INBOX-SIGNING.md, #112). Read from `oss/inbox_sig.py`, `oss/oss_mcp.py`, `oss/bridged.py` and `oss/cli.py`.

*Docs note: #112 had not merged when this was written, so this section lives in its own file; the lines to fold into INBOX-SIGNING.md are listed at the end.*

## The rule

**Never silently trust existing lines.** A key is made on its own only the first time (the one-time migration of an inbox from before signing, where the lines already there stay readable as legacy). A key that existed and is now gone is a *lost* key, and the code does not make a new one over lines it cannot vouch for: whoever could delete the key could also have appended lines, and recording the current files as legacy would accept them.

## How a lost key is told from a first key

Evidence that is not the key file:

1. **Two `keyed` markers** (mode 0600, no secret in them). They are written when a key is first made, and also the first time any reader finds a key that was made before the markers existed (or one marker is missing). One is `inbox.jsonl.keyed` beside the key. The other is **outside the agent's directory**: `~/.oss/inbox-keyed/<hash of the key path>`, which is where the agent-directory-wide delete (the key, its marker and everything beside them) does not reach. Either one makes a missing key a lost key. An inbox that does not sit under `agents/NAME/` has only the first.
2. **A signed record.** Any line carrying a `mac` field, in the inbox or in the pull inbox (the first 16 MiB of each is scanned), proves a key existed.

What an attacker who can write your files can still do (everything runs as your user, so this is not closable without a place the user's own processes cannot write; the daemon ledger is the same user's file too, so it was not used):
- delete the key, **both** markers and every line carrying a `mac` (or replace the inbox with unsigned lines): the next join looks like a first creation and trusts what is there;
- **plant a key file of their own**: a key that exists is used as it is, so the attacker can sign lines. That is the "same user can sign" limit of the inbox signing page, not new here.
The markers and the signed-record check cost one more step each and make the common case (delete the key, append lines) fail closed. Readers check the marker only (not the 16 MiB scan) on every read; the scan runs when a key is about to be created.

## What happens on a lost key

| Inbox and pull inbox | Result |
|---|---|
| Either file has bytes | **Refused.** No key is made, no legacy is recorded, both files are left byte for byte as they are. Nothing is delivered from them: the channel pump, the pull reader, `oss_inbox` (by id and list), `find_message` and the daemon's delivery check all stop with "inbox key was removed and is not re-created on its own...". `oss join` stops **before it writes anything** ("oss join: inbox key removed; run `oss recover-key --agent NAME --yes`. The inbox was left untouched and nothing was changed.", exit 1). One rate-limited line (`inbox-key-recreate-refused`, at most once a minute per inbox) names the agent and the recovery command, whichever of these meets the lost key first (creation, join, the pump, the pull reader, the daemon). |
| Both are empty or absent | A new key with `legacy: {}` is made, and `inbox-key-recreated` is logged. |

## Recover

```
oss recover-key --agent NAME --yes
```

Makes a new key that trusts **no** existing line (`legacy` is `{}`). The inbox and pull inbox are not touched: old lines stay on disk and are rejected (`unsigned`, or `bad-mac` for lines signed with the old key), new messages are signed with the new key and delivered. Without `--yes` it exits 2 and does nothing (there is no prompt). It refuses when a usable key exists (nothing to recover); a corrupt or loose key file is replaced. No network and no hub call. It logs `inbox-key-recovered` with the agent and the two file sizes (`inbox_bytes`, `pull_bytes`) and prints those sizes; the key is never printed.

## Events

| Event | Level | `error_code` | Fields |
|---|---|---|---|
| `inbox-key-recreate-refused` | WARN | `W_INBOX_KEY_RECREATE_REFUSED` | `agent`, `recover` (the command) |
| `inbox-key-recreated` | INFO | none | `agent` |
| `inbox-key-recovered` | INFO | none | `agent`, `inbox_bytes`, `pull_bytes` |
| `inbox-key-unusable` | ERROR | `E_INBOX_KEY_UNUSABLE` | `error` ("inbox key removed; run `oss recover-key --agent NAME --yes`", with the agent named, when a reader hits it) |

## Gaps

- `oss status` and `oss doctor` report no inbox key state today, so nothing was added to them; a lost key shows in the log lines above and in the join/recover output.
- A reader of a machine whose key is missing, with **no** marker and no `AB_INBOX_SIGNED=1`, still reads as before (it is not a lost key as far as it can tell; the signed-record scan is not run on the read path).
- The two checks above are the whole of the evidence (see the attacker note).
- Lines already on disk when recovery runs are never delivered, even your own old ones; to keep one, copy it out before.

## Lines for docs/INBOX-SIGNING.md (once #112 has merged)

- In "Who rotates it": replace "A new key records the inbox and pull files as they are at that moment as the new legacy prefix" with "A key that existed is not re-created over a nonempty inbox: see docs/INBOX-RECOVERY.md; the way back is `oss recover-key --agent NAME --yes`, which trusts no existing line."
- In the events table add `inbox-key-recreate-refused`, `inbox-key-recreated` and `inbox-key-recovered` as in the table above.

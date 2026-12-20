# Local at-rest key: two keys on one machine

**When you see it.** `oss push`, `oss pull`, `oss hydrate` or `oss capture` stops with "two local at-rest keys exist": one in the macOS Keychain (service `oss-local-at-rest`) and one in `~/.oss/keys/local-at-rest.key` (or `$OSS_HOME/keys/`). OSS does not choose between them, and it changed nothing.

**How it happens.** Before SEC-LOCALKEY-LOCKED-01, a locked or unresponsive Keychain was read as "no key here", so OSS minted a second key in the file. Once the Keychain was readable again, both existed. Objects written in between were encrypted with whichever key OSS used at that time.

**The rule. Never delete a key until the data it encrypted is confirmed readable with the other one.** A deleted key cannot be recovered, and the encrypted objects cannot be opened without it.

## 1. Keep both

Copy the key file somewhere safe before you do anything else, for example `cp -p ~/.oss/keys/local-at-rest.key ~/local-at-rest.key.bak` (mode 600). Do not delete the Keychain item. Neither copy is printed or logged by OSS; do not paste them into chats or tickets.

## 2. Tell which key encrypted which data

Every key has an id, `lk-` plus 8 hex characters. It is not secret. Every encrypted object carries the id of the key that wrote it, and a failed read names the wanted id and the ids available. To see your two ids:

- the file key: the text before the first `:` in `local-at-rest.key` (`cut -d: -f1 ~/.oss/keys/local-at-rest.key`);
- the Keychain key: `security find-generic-password -s oss-local-at-rest -a "$HOME/.oss" -w | cut -d: -f1` (use your OSS home path as the account; macOS may ask you to allow access).

Then run a read with each backend selected (step 3). A command that succeeds shows that backend's key opens that data. A "these objects were encrypted with key lk-xxxx" error names the id that data needs.

## 3. Choose a backend (the way out)

Set `OSS_LOCAL_KEY_BACKEND` for the command, or in your shell profile:

- `OSS_LOCAL_KEY_BACKEND=keychain` uses only the Keychain key and ignores the file;
- `OSS_LOCAL_KEY_BACKEND=file` uses only the key file and does not touch the Keychain.

With a backend chosen, OSS uses only that key and writes new objects with it. Check every object set you care about (`oss hydrate`, `oss pull --out` into a scratch directory) under each backend before you decide.

## 4. Settle on one key

If one backend opens all of your data, keep using it with `OSS_LOCAL_KEY_BACKEND` set, and leave the other key in place until you have used the data for a while. Only when everything it encrypted is confirmed readable with the other key may you remove it. If some data needs one key and some the other, keep both and keep the explicit setting; re-encrypting under one key is a separate step that is not provided yet.

If the two keys are **byte-identical** the message says so. Either choice then opens the same data, but OSS still asks you to choose, so nothing is picked silently.

## Do not

- delete the Keychain item or the key file to "make the error go away";
- copy one key over the other;
- run anything that rewrites objects before the check in step 2 passes.

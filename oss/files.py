"""Idempotent, reversible config edits. Every edit appends to a manifest so `oss leave` removes exactly what
`oss join` added: a JSON key path, or a marked block in a TOML file. Nothing else in the file is touched."""
import json, os, shutil, tempfile, time
from pathlib import Path


DRY = None   # `oss join --dry-run` sets this to a list: edits are checked and recorded in the manifest, nothing is written


class Conflict(ValueError):
    """Something else already owns the key; refuse rather than overwrite."""


def atomic_write(path, text, mode=None):
    path = Path(path)
    if DRY is not None:
        DRY.append(str(path))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o7777
        except OSError:
            mode = 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".oss-", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)   # never writes through a symlink at path
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def backup(path):
    """One backup per file, made before our first edit: <file>.pre-oss."""
    path = Path(path)
    if DRY is not None:
        return None
    bak = path.with_name(path.name + ".pre-oss")
    if path.exists() and not bak.exists():
        shutil.copy2(path, bak)
        return str(bak)
    return str(bak) if bak.exists() else None


def _load_json(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, False
    if not text.strip():
        return {}, True
    try:
        obj = json.loads(text)
    except ValueError as e:
        raise ValueError(f"{path}: invalid JSON, refusing to touch it ({e})") from e
    if not isinstance(obj, dict):
        raise ValueError(f"{path}: top level is not an object, refusing to touch it")
    return obj, True


def _record(manifest, entry):
    manifest[:] = [e for e in manifest if not (e["type"] == entry["type"] and e["file"] == entry["file"]
                                               and e.get("keypath") == entry.get("keypath")
                                               and e.get("block") == entry.get("block"))]
    manifest.append(entry)


def json_set(path, keypath, value, manifest, replace=False):
    """Set keypath (list of keys) to value, creating objects on the way. Returns True when the file changed."""
    path = Path(path)
    obj, existed = _load_json(path)
    cur, made = obj, []
    for k in keypath[:-1]:
        nxt = cur.get(k)
        if nxt is None:
            nxt = cur[k] = {}
            made.append(k)
        elif not isinstance(nxt, dict):
            raise Conflict(f"{path}: {'.'.join(keypath[:keypath.index(k) + 1])} is not an object")
        cur = nxt
    last = keypath[-1]
    if last in cur and cur[last] != value and not replace:
        raise Conflict(f"{path}: {'.'.join(keypath)} already exists with different settings; "
                       "remove it or pass --replace")
    prior_entry = next((e for e in manifest if e["type"] == "json" and e["file"] == str(path)
                        and e["keypath"] == keypath), None)
    if last in cur and cur[last] == value:
        if not prior_entry:
            _record(manifest, {"type": "json", "file": str(path), "keypath": keypath, "created_file": False,
                               "created_parents": [], "preexisting": True})
        return False
    bak = backup(path) if existed else None
    replaced = cur.get(last) if last in cur else None
    cur[last] = value
    atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    if prior_entry and not prior_entry.get("preexisting"):   # our own earlier edit: keep what undoing it needs
        made, replaced = prior_entry.get("created_parents", []), prior_entry.get("replaced")
        existed, bak = not prior_entry.get("created_file"), prior_entry.get("backup")
    _record(manifest, {"type": "json", "file": str(path), "keypath": keypath, "created_file": not existed,
                       "created_parents": made, "backup": bak, "replaced": replaced})
    return True


def json_unset(entry):
    """Remove the key an entry added (only if it is still there), then any parents we created if empty."""
    path = Path(entry["file"])
    if entry.get("preexisting"):
        return False   # the key was already there and identical before join: not ours to delete
    obj, existed = _load_json(path)
    if not existed:
        return False
    chain, cur = [obj], obj
    for k in entry["keypath"][:-1]:
        cur = cur.get(k) if isinstance(cur, dict) else None
        if not isinstance(cur, dict):
            return False
        chain.append(cur)
    last = entry["keypath"][-1]
    if last not in chain[-1]:
        return False
    if entry.get("replaced") is not None:
        chain[-1][last] = entry["replaced"]
    else:
        del chain[-1][last]
    for depth in range(len(chain) - 1, 0, -1):   # prune only parents join created, bottom-up
        key = entry["keypath"][depth - 1]
        if key in entry.get("created_parents", []) and not chain[depth]:
            del chain[depth - 1][key]
    if not obj and entry.get("created_file"):
        path.unlink(missing_ok=True)
    else:
        atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    return True


def _markers(block):
    return f"# >>> oss:{block} (managed by oss; do not edit) >>>", f"# <<< oss:{block} <<<"


def toml_block(path, block, body, manifest, section=None):
    """Insert body between marker comments. If `section` (e.g. "mcp_servers.oss") already exists outside our
    markers, that is a conflict. Returns True when the file changed."""
    path = Path(path)
    begin, end = _markers(block)
    try:
        text = path.read_text(encoding="utf-8")
        existed = True
    except FileNotFoundError:
        text, existed = "", False
    new_block = f"{begin}\n{body.rstrip()}\n{end}\n"
    if begin in text and end in text:
        i = text.index(begin)
        j = text.index(end, i) + len(end)
        if text[i:j] == new_block.rstrip("\n"):
            return False
        out = text[:i] + new_block.rstrip("\n") + text[j:]
    else:
        if section and f"[{section}" in text:
            raise Conflict(f"{path}: [{section}] already exists outside oss's block; remove it or choose another name")
        out = text + ("" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")) + new_block
    bak = backup(path) if existed else None
    try:   # a TOML we cannot parse would be broken further by an edit; also validate our result
        import tomllib
        if text.strip():
            tomllib.loads(text)
        tomllib.loads(out)
    except ValueError as e:
        raise ValueError(f"{path}: not valid TOML before or after the edit ({e}); not writing") from e
    atomic_write(path, out)
    _record(manifest, {"type": "toml", "file": str(path), "block": block, "created_file": not existed, "backup": bak})
    return True


def toml_unblock(entry):
    path = Path(entry["file"])
    begin, end = _markers(entry["block"])
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    if begin not in text or end not in text:
        return False
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    out = (head.rstrip("\n") + "\n" + tail.lstrip("\n")) if head.strip() or tail.strip() else ""
    if not out.strip() and entry.get("created_file"):
        path.unlink(missing_ok=True)
    else:
        atomic_write(path, out if out.strip() else "")
    return True


def remove_entries(manifest):
    n = 0
    for e in reversed(manifest):
        n += bool({"json": json_unset, "mdblock": md_unblock}.get(e["type"], toml_unblock)(e))
    return n


# --------------------------------------------------------------------------- markdown blocks (CLAUDE.md / AGENTS.md)

def _md_markers(block):
    return f"<!-- oss:{block} begin (managed by oss; do not edit) -->", f"<!-- oss:{block} end -->"


def md_block(path, block, body, manifest=None):
    """Write body between marker comments in a markdown file, replacing a previous block with the same name.
    Idempotent: returns False (and does not touch the file) when the block is already identical."""
    path = Path(path)
    begin, end = _md_markers(block)
    try:
        text, existed = path.read_text(encoding="utf-8"), True
    except FileNotFoundError:
        text, existed = "", False
    new_block = f"{begin}\n{body.strip()}\n{end}"
    if begin in text and end in text:
        i = text.index(begin)
        j = text.index(end, i) + len(end)
        if text[i:j] == new_block:
            return False
        out = text[:i] + new_block + text[j:]
    else:
        out = text + ("" if not text else ("\n" if text.endswith("\n\n") else ("\n\n" if text.endswith("\n") else "\n\n"))) + new_block + "\n"
    bak = backup(path) if existed else None
    atomic_write(path, out)
    if manifest is not None:
        prior = next((e for e in manifest if e["type"] == "mdblock" and e["file"] == str(path) and e["block"] == block), None)
        _record(manifest, {"type": "mdblock", "file": str(path), "block": block,
                           "created_file": prior["created_file"] if prior else not existed,
                           "backup": prior.get("backup") if prior else bak})
    return True


def md_unblock(entry):
    path = Path(entry["file"])
    begin, end = _md_markers(entry["block"])
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    if begin not in text or end not in text:
        return False
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    out = (head.rstrip("\n") + "\n\n" + tail.lstrip("\n")) if head.strip() and tail.strip() else \
          ((head.rstrip("\n") + "\n") if head.strip() else tail.lstrip("\n"))
    if not out.strip() and entry.get("created_file"):
        path.unlink(missing_ok=True)
    else:
        atomic_write(path, out)
    return True

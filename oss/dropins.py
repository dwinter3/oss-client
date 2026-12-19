"""The drop-in manifest `oss join` keeps for the daemon (SEC-DROPIN-MANIFEST): $OSS_HOME/state/dropins.json, mode 0600, in a 0700
directory: {"v": 1, "dropins": {name: {"sha256": hex of the exact drop-in bytes, "binary": {"path", "real"}?}}}. The daemon (bridged.load_agents)
reads it through `dropin_manifest` in bridged.json and loads only listed, unmodified drop-ins."""
import json, os
from pathlib import Path

from . import bridged, files, paths


def manifest_path():
    return paths.home() / "state" / "dropins.json"


def read():
    """(dict of entries, raw bytes or None). A missing file is empty; a corrupt one is replaced, never half-trusted."""
    p = manifest_path()
    try:
        raw = p.read_bytes()
        ents = json.loads(raw).get("dropins")
        return (ents if isinstance(ents, dict) else {}), raw
    except (OSError, ValueError, AttributeError):
        return {}, None


def _write(ents):
    p = manifest_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    files.atomic_write(p, json.dumps({"v": 1, "dropins": ents}, indent=2, sort_keys=True) + "\n", 0o600)


def record(name, raw, binary=None):
    ents, prior = read()
    ent = {"sha256": bridged.dropin_hash(raw)}
    if binary:
        ent["binary"] = binary
    ents[name] = ent
    _write(ents)
    return prior


def remove(name):
    ents, _ = read()
    if name in ents:
        del ents[name]
        _write(ents)


def restore(prior_raw):
    """Put the manifest back exactly as it was before this join (or remove it if there was none)."""
    p = manifest_path()
    if prior_raw is None:
        p.unlink(missing_ok=True)
    else:
        files.atomic_write(p, prior_raw.decode("utf-8"), 0o600)


def recorded_binary(exe):
    return {"path": str(exe), "real": os.path.realpath(exe)} if exe else None


def enable(cfg_path, cfg, dropin_dir):
    """Make the daemon enforce the manifest. If bridged.json has no `dropin_manifest` yet, adopt the drop-ins already in agents.d
    (they were accepted before this change; the names are returned so join can show them), then add the key atomically."""
    adopted = []
    if cfg.get("dropin_manifest"):
        return adopted
    ents, _ = read()
    if Path(dropin_dir).is_dir():
        for f in sorted(Path(dropin_dir).glob("*.json")):
            if f.is_file() and not f.is_symlink() and f.stem not in ents:
                ents[f.stem] = {"sha256": bridged.dropin_hash(f.read_bytes())}
                adopted.append(f.stem)
    _write(ents)
    cur = json.loads(Path(cfg_path).read_text())
    cur["dropin_manifest"] = str(manifest_path())
    files.atomic_write(Path(cfg_path), json.dumps(cur, indent=2) + "\n")   # keeps the file's existing mode
    cfg["dropin_manifest"] = cur["dropin_manifest"]
    return adopted

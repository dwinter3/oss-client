"""OpenSubspace (OSS) client: the oss CLI, the local daemon, the MCP shim. Deterministic: no model calls."""
try:
    from importlib.metadata import version as _v
    __version__ = _v("oss-client")
except Exception:  # noqa: BLE001  (running from a source tree or a zipped wheel)
    __version__ = "0.0.0+src"

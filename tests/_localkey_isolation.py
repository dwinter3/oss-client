"""Shared by tests that can create the local at-rest key: point OSS_HOME at a temp dir and keep the macOS Keychain out of it,
so a test run never writes ~/.oss/keys or a real Keychain item. Use as setUpModule/tearDownModule."""
import os, shutil, tempfile  # noqa: E401

_state = {}


def setUpModule():
    _state["dir"] = tempfile.mkdtemp(prefix="oss-lk-")
    _state["old"] = {k: os.environ.get(k) for k in ("OSS_HOME", "OSS_LOCAL_KEY_BACKEND")}
    os.environ["OSS_HOME"] = _state["dir"]
    os.environ["OSS_LOCAL_KEY_BACKEND"] = "file"


def tearDownModule():
    for k, v in _state["old"].items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(_state["dir"], ignore_errors=True)

"""Pluggable envelope around each record: {"v":1,"alg":...}. `id` and `type` stay in the clear so a store can
dedupe and route without reading the record."""
from . import SCHEMA_VERSION

ALGS = ("none", "aes256gcm+kms")


class EnvelopeError(ValueError):
    pass


def seal(record, alg="none", **_opts):
    if alg == "none":
        # TODO(server side): "aes256gcm+kms" encrypts `record` on the client with a data key wrapped by a KMS key
        # the hosted service does not hold, then stores {"kid","iv","ct"} here instead of "record". The server
        # then stores ciphertext only. Not implemented in this client build.
        return {"v": SCHEMA_VERSION, "alg": "none", "id": record["id"], "type": record["type"], "record": record}
    if alg in ALGS:
        raise NotImplementedError(f"envelope alg {alg!r} needs the server-side key service, which is not available yet")
    raise EnvelopeError(f"unknown envelope alg {alg!r}")


def open_envelope(env):
    if not isinstance(env, dict) or env.get("v") != SCHEMA_VERSION:
        raise EnvelopeError("unsupported envelope version")
    if env.get("alg") == "none":
        rec = env.get("record")
        if not isinstance(rec, dict):
            raise EnvelopeError("envelope has no record")
        return rec
    raise EnvelopeError(f"cannot open envelope alg {env.get('alg')!r} in this client build")

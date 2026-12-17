"""Pluggable envelope around each record: {"v":1,"alg":...}. `id` and `type` stay in the clear so a store can
dedupe and route without reading the record."""
from . import SCHEMA_VERSION

ALGS = ("none", "aes256gcm+kms")


class EnvelopeError(ValueError):
    pass


def routing(record, scope):
    """The fields that stay in the clear so a store can route, dedupe and index without reading the record."""
    return {"id": record["id"], "type": record["type"], "harness": record["harness"], "scope": scope,
            "created_at": record.get("created_at")}


def year(created_at):
    return created_at[:4] if created_at and created_at[:4].isdigit() else "unknown"


def object_key(env, tenant=None):
    """Store key for an envelope: [tenants/<tenant>/]<scope>/<harness>/<type>/<yyyy>/<id>.json.enc.
    Locally capture writes the tenant-less form; `oss push` prepends tenants/<tenant>/ and uploads the same bytes."""
    k = f"{env['scope']}/{env['harness']}/{env['type']}/{year(env.get('created_at'))}/{env['id']}.json.enc"
    return f"tenants/{tenant}/{k}" if tenant else k


def seal(record, alg="none", scope="personal", **_opts):
    if alg == "none":
        # TODO(server side): "aes256gcm+kms" encrypts `record` on the client with a data key wrapped by a KMS key
        # the hosted service does not hold, then stores {"kid","iv","ct"} here instead of "record"; the routing fields stay clear. The server
        # then stores ciphertext only. Not implemented in this client build.
        return {"v": SCHEMA_VERSION, "alg": "none", **routing(record, scope), "record": record}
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

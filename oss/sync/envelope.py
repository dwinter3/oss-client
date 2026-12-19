"""Pluggable envelope around each record: {"v":1,"alg":...}. `id`, `type`, `harness`, `scope` and `created_at` stay in the
clear so a store can dedupe, route and index without reading the record. alg none is the local plaintext form; alg
local-aesgcm-v1 is the local at-rest form (key in localkey.py); aes256gcm+kms (crypto.py) is what leaves the machine."""
from . import SCHEMA_VERSION, crypto, localkey

ALGS = ("none", crypto.LOCAL_ALG, crypto.ALG)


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


def seal(record, alg="none", scope="personal", dk=None, lk=None, **_opts):
    """alg none: the local plaintext form (`oss capture --plaintext`; never uploaded). local-aesgcm-v1: the local at-rest form,
    needs a localkey.LocalKey. aes256gcm+kms: needs a crypto.DataKey
    (`oss push` obtains one from the service); the routing fields stay clear and are bound as AAD."""
    if alg == "none":
        return {"v": SCHEMA_VERSION, "alg": "none", **routing(record, scope), "record": record}
    if alg == crypto.LOCAL_ALG:
        if lk is None:
            raise EnvelopeError("local-aesgcm-v1 needs the local key (localkey.get_or_create())")
        return crypto.encrypt_local(record, {"v": SCHEMA_VERSION, **routing(record, scope)}, lk)
    if alg == crypto.ALG:
        if dk is None:
            raise NotImplementedError("aes256gcm+kms needs a data key from the service: capture writes local objects "
                                      "(local-aesgcm-v1, or alg none with --plaintext), and `oss push` encrypts them as it uploads")
        return crypto.encrypt_record(record, {"v": SCHEMA_VERSION, **routing(record, scope)}, dk)
    raise EnvelopeError(f"unknown envelope alg {alg!r}")


class LocalKeyProblem(EnvelopeError):
    """A local-aesgcm-v1 object that cannot be opened here: no key, wrong key, or altered. Callers must stop, not skip."""


def open_envelope(env, key_for=None, local_key=None):
    """Return the record. alg none needs nothing; local-aesgcm-v1 needs local_key(kid) -> LocalKey (default: the machine's key); aes256gcm+kms needs key_for(env) -> crypto.DataKey."""
    if not isinstance(env, dict) or env.get("v") != SCHEMA_VERSION:
        raise EnvelopeError("unsupported envelope version")
    if env.get("alg") == "none":
        rec = env.get("record")
        if not isinstance(rec, dict):
            raise EnvelopeError("envelope has no record")
        return rec
    if env.get("alg") == crypto.ALG:
        if key_for is None:
            raise EnvelopeError("encrypted envelope: pull it with `oss pull` (it needs a data key from the service)")
        try:
            return crypto.decrypt_envelope(env, key_for(env))
        except crypto.CryptoError as e:
            raise EnvelopeError(str(e)) from e
    if env.get("alg") == crypto.LOCAL_ALG:
        try:
            lk = local_key(env.get("kid")) if local_key else localkey.require(env.get("kid"))
            try:
                return crypto.decrypt_local(env, lk)
            finally:
                if not local_key:
                    lk.wipe()
        except (localkey.LocalKeyError, crypto.CryptoError) as e:
            raise LocalKeyProblem(str(e)) from e
    raise EnvelopeError(f"cannot open envelope alg {env.get('alg')!r} in this client build")

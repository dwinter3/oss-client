"""The one crypto module (see the PQC notes: versioned, algorithm id in the header, one central library).

aes256gcm+kms: the record is encrypted on this machine with AES-256-GCM under a data key that KMS generated and wrapped
for one scope. The service never receives a plaintext record. The routing fields (v, alg, id, type, harness, scope,
created_at, kid) stay in the clear and are bound to the ciphertext as associated data (AAD), so moving a ciphertext to
another id, type or scope, or editing a routing field, makes decryption fail.

Plaintext data keys live in a bytearray that is overwritten after use. Python cannot promise more than that (the
cryptography library copies the key internally, and a base64 string from the wire is immutable), so this is
best effort; keys are never logged, printed or written to disk."""
import base64, binascii, json, os

ALG = "aes256gcm+kms"
NONCE_LEN = 12
KEY_LEN = 32
HEADER_FIELDS = ("v", "alg", "id", "type", "harness", "scope", "created_at", "kid")
ENVELOPE_FIELDS = HEADER_FIELDS + ("wrapped_key", "nonce", "ct")


class CryptoError(ValueError):
    pass


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as e:   # the installer pulls it in; a bare source checkout may not have it
        raise CryptoError("the 'cryptography' package is required for aes256gcm+kms (pip install cryptography, "
                          "or `oss update` to a release that installs it)") from e
    return AESGCM


class DataKey:
    """A plaintext data key plus the wrapped (KMS-encrypted) copy that travels with each ciphertext."""

    def __init__(self, plaintext, wrapped_b64, kid):
        if len(plaintext) != KEY_LEN:
            raise CryptoError("data key must be 32 bytes")
        self._k = bytearray(plaintext)
        self.wrapped_key, self.kid = wrapped_b64, kid

    @classmethod
    def from_b64(cls, plaintext_b64, wrapped_b64, kid):
        raw = base64.b64decode(plaintext_b64, validate=True)
        try:
            return cls(raw, wrapped_b64, kid)
        finally:
            del raw

    def key(self):
        if self._k is None:
            raise CryptoError("data key already wiped")
        return self._k

    def wipe(self):
        if self._k is not None:
            for i in range(len(self._k)):
                self._k[i] = 0
            self._k = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.wipe()

    def __repr__(self):
        return "<DataKey redacted>"


def aad(env):
    """Canonical bytes of the routing fields: what the ciphertext is bound to."""
    return json.dumps({k: env.get(k) for k in HEADER_FIELDS}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode()


def encrypt_record(record, header, dk):
    """header: {v, id, type, harness, scope, created_at}. Returns the envelope dict (ciphertext only)."""
    env = {**{k: header.get(k) for k in HEADER_FIELDS if k not in ("alg", "kid")}, "alg": ALG, "kid": dk.kid}
    nonce = os.urandom(NONCE_LEN)
    plain = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ct = _aesgcm()(bytes(dk.key())).encrypt(nonce, plain, aad(env))
    return {**env, "wrapped_key": dk.wrapped_key, "nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ct).decode()}


# ---- local at-rest form: local-aesgcm-v1 ----------------------------------------------------------------------------
# The key is the per-OSS-home local key (localkey.py), not a KMS data key; nothing is wrapped and nothing leaves the machine.
# AAD = the routing fields (including alg and kid) plus the object's own store path, so a ciphertext moved to another id,
# type, harness, scope, year or path, or with an edited routing field, fails the GCM tag check.
LOCAL_ALG = "local-aesgcm-v1"
LOCAL_FIELDS = ("v", "alg", "id", "type", "harness", "scope", "created_at", "kid", "nonce", "ct")


def local_path(env):
    year = (env.get("created_at") or "")[:4]
    year = year if year.isdigit() else "unknown"
    return f"{env.get('scope')}/{env.get('harness')}/{env.get('type')}/{year}/{env.get('id')}.json.enc"


def local_aad(env):
    d = {k: env.get(k) for k in HEADER_FIELDS}
    d["path"] = local_path(env)
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def encrypt_local(record, header, lk):
    env = {**{k: header.get(k) for k in HEADER_FIELDS if k not in ("alg", "kid")}, "alg": LOCAL_ALG, "kid": lk.kid}
    nonce = os.urandom(NONCE_LEN)                 # fresh per object
    plain = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ct = _aesgcm()(bytes(lk.key())).encrypt(nonce, plain, local_aad(env))
    return {**env, "nonce": base64.b64encode(nonce).decode(), "ct": base64.b64encode(ct).decode()}


def check_local_shape(env):
    if not isinstance(env, dict) or env.get("alg") != LOCAL_ALG:
        raise CryptoError("not a local-aesgcm-v1 envelope")
    if set(env) != set(LOCAL_FIELDS):
        raise CryptoError("envelope has missing or unexpected fields")
    try:
        if len(base64.b64decode(env["nonce"], validate=True)) != NONCE_LEN or len(base64.b64decode(env["ct"], validate=True)) < 16:
            raise CryptoError("bad nonce or ciphertext")
    except (binascii.Error, ValueError, TypeError) as e:
        raise CryptoError("envelope fields are not base64") from e


def decrypt_local(env, lk):
    check_local_shape(env)
    try:
        plain = _aesgcm()(bytes(lk.key())).decrypt(base64.b64decode(env["nonce"]), base64.b64decode(env["ct"]), local_aad(env))
    except CryptoError:
        raise
    except Exception as e:  # noqa: BLE001  (InvalidTag: wrong key, edited ciphertext, moved object or edited routing field)
        raise CryptoError("decryption failed: wrong local key, or the object was altered or moved") from e
    try:
        rec = json.loads(plain.decode("utf-8"))
    except ValueError as e:
        raise CryptoError("decrypted payload is not JSON") from e
    if not isinstance(rec, dict):
        raise CryptoError("decrypted payload is not a record")
    return rec


def check_shape(env):
    """Is this a well-formed ciphertext envelope (and nothing else)? Raises CryptoError."""
    if not isinstance(env, dict) or env.get("alg") != ALG:
        raise CryptoError("not an aes256gcm+kms envelope")
    if set(env) != set(ENVELOPE_FIELDS):
        raise CryptoError("envelope has missing or unexpected fields")
    try:
        if len(base64.b64decode(env["nonce"], validate=True)) != NONCE_LEN or len(base64.b64decode(env["ct"], validate=True)) < 16:
            raise CryptoError("bad nonce or ciphertext")
        base64.b64decode(env["wrapped_key"], validate=True)
    except (binascii.Error, ValueError, TypeError) as e:
        raise CryptoError("envelope fields are not base64") from e


def decrypt_envelope(env, dk):
    check_shape(env)
    try:
        plain = _aesgcm()(bytes(dk.key())).decrypt(base64.b64decode(env["nonce"]), base64.b64decode(env["ct"]), aad(env))
    except CryptoError:
        raise
    except Exception as e:  # noqa: BLE001  (InvalidTag: wrong key, edited ciphertext or edited routing field)
        raise CryptoError("decryption failed: the object was altered or the key is wrong") from e
    try:
        rec = json.loads(plain.decode("utf-8"))
    except ValueError as e:
        raise CryptoError("decrypted payload is not JSON") from e
    if not isinstance(rec, dict):
        raise CryptoError("decrypted payload is not a record")
    return rec


def refuse_plaintext(raw):
    """Last gate before any upload: these exact bytes must be a ciphertext envelope. Raises CryptoError."""
    try:
        env = json.loads(raw)
    except ValueError as e:
        raise CryptoError("refusing to upload: object is not a JSON envelope") from e
    if isinstance(env, dict) and ("record" in env or env.get("alg") != ALG):
        raise CryptoError("refusing to upload a plaintext object (alg none)")
    check_shape(env)

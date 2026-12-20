"""`oss push` / `oss pull`: the encrypted network context store.

The service (never this code) holds the bucket and the KMS key. This client asks it for a data key per push batch,
encrypts every record locally (aes256gcm+kms, see crypto.py), uploads the ciphertext through a presigned URL and
commits it. Nothing is ever uploaded unless the exact bytes pass crypto.refuse_plaintext. Pull lists the index,
downloads, verifies sha256 and the routing fields, decrypts and writes the same plaintext tree `oss capture` writes,
so `oss hydrate` works on it."""
import base64, hashlib, json, re, urllib.error, urllib.parse, urllib.request
from pathlib import Path

from .. import files
from . import capture, crypto, envelope, localkey

BATCH = 25            # objects per data key and per put-url / get-url call
COMMIT_BATCH = 10
HARNESS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
YEAR_RE = re.compile(r"^(\d{4}|unknown)$")
ID_RE = re.compile(r"^[0-9a-f]{32}$")
SCOPE_RE = re.compile(r"^(team|ent|grp)_[0-9a-f]{16}$")
TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class StoreError(RuntimeError):
    """A failed service call. Carries the HTTP status and the service's short error code, never a body or credential."""

    def __init__(self, status, code, what=""):
        super().__init__(f"{what + ': ' if what else ''}HTTP {status} {code}".strip())
        self.status, self.code = status, code


class StoreClient:
    def __init__(self, api, credential, agent_id=None, timeout=30):
        if not api.startswith("https://") and not api.startswith("http://127.0.0.1"):
            raise SystemExit("oss: the store API must be https")
        self.api, self._cred, self.agent_id, self.timeout = api.rstrip("/"), credential, agent_id, timeout

    def __repr__(self):
        return f"<StoreClient {self.api}>"

    # ---- transport (tests replace these two)
    def _http(self, method, path, body=None, query=None):
        url = self.api + path + ("?" + urllib.parse.urlencode(query) if query else "")
        headers = {"authorization": f"Bearer {self._cred}", "content-type": "application/json"}
        if self.agent_id:
            headers["x-oss-agent-id"] = self.agent_id
        req = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read() or b"{}").get("error", "")
            except ValueError:
                err = ""
            return e.code, {"error": str(err)[:80]}

    def _blob(self, method, url, headers=None, data=None):
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    # ---- API
    def call(self, method, path, body=None, query=None, what=""):
        st, out = self._http(method, path, body, query)
        if st != 200:
            raise StoreError(st, (out or {}).get("error", ""), what)
        return out

    def datakey(self, scope, tenant=None):
        out = self.call("POST", "/v1/store/datakey", {"scope": scope, **({"tenant": tenant} if tenant else {})}, what="datakey")
        return crypto.DataKey.from_b64(out["plaintext"], out["wrapped_key"], out["kid"])

    def decrypt_key(self, scope, wrapped_key, kid, tenant=None):
        out = self.call("POST", "/v1/store/decrypt-key", {"scope": scope, "wrapped_key": wrapped_key,
                                                          **({"tenant": tenant} if tenant else {})}, what="decrypt-key")
        return crypto.DataKey.from_b64(out["plaintext"], wrapped_key, kid)

    def list(self, scope, type=None, since=None):
        after = None
        while True:
            q = {"scope": scope, **({"type": type} if type else {}), **({"since": since} if since else {}),
                 **({"after": after} if after else {})}
            out = self.call("GET", "/v1/store/list", query=q, what="list")
            yield from out["objects"]
            after = out.get("next")
            if not after:
                return

    def put_urls(self, scope, items):
        return self.call("POST", "/v1/store/put-url", {"scope": scope, "items": items}, what="put-url")["results"]

    def upload(self, url, headers, raw):
        st, _ = self._blob("PUT", url, headers, raw)
        if st != 200:
            raise StoreError(st, "upload failed")

    def commit(self, scope, items):
        return self.call("POST", "/v1/store/commit", {"scope": scope, "items": items}, what="commit")["results"]

    def get_urls(self, scope, items):
        return self.call("POST", "/v1/store/get-url", {"scope": scope, "items": items}, what="get-url")["results"]

    def download(self, url):
        st, data = self._blob("GET", url)
        if st != 200:
            raise StoreError(st, "download failed")
        return data


# --------------------------------------------------------------------------------------------- push

def _scan(root):
    """Yield (path, envelope) for every object under root = <indir>/<local scope>."""
    for p in sorted(Path(root).glob("*/*/*/*.json.enc")):   # <harness>/<type>/<yyyy>/<id>.json.enc
        try:
            yield p, json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            yield p, None


def _wire(raw_env):
    return (json.dumps(raw_env, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def push(client, scope, indir, tenant, from_scope="personal", say=lambda m: None):
    """Encrypt and upload every local object not already in the index. Returns counts; failures are listed, not raised."""
    if not SCOPE_RE.match(scope):
        raise ValueError("--scope must be a registry scope id (team_..., ent_... or grp_...)")
    if not TENANT_RE.match(tenant or ""):
        raise ValueError("a tenant is required (--tenant or the daemon config)")
    root = Path(indir) / from_scope
    if not root.is_dir():
        raise ValueError(f"nothing to push: {root} does not exist (run `oss capture --out {indir}` first)")
    remote = {o["key"] for o in client.list(scope)}
    res = {"pushed": 0, "already_stored": 0, "refused_plaintext": 0, "skipped_invalid": 0, "failed": [], "scanned": 0}
    todo = []
    for path, env in _scan(root):
        res["scanned"] += 1
        if not isinstance(env, dict) or not isinstance(env.get("id"), str) or env.get("v") != 1:
            res["skipped_invalid"] += 1
            continue
        try:
            local_key = envelope.object_key({**env, "scope": from_scope})
            if Path(indir, from_scope, local_key.split("/", 1)[1]) != path:
                raise ValueError("path does not match the object's routing fields")
            net = {**env, "scope": scope}
            _check_parts(net)
        except (ValueError, KeyError, TypeError):
            res["skipped_invalid"] += 1
            continue
        key = envelope.object_key(net, tenant)
        if key in remote:
            res["already_stored"] += 1
        else:
            todo.append((key, env))
    for i in range(0, len(todo), BATCH):
        _push_batch(client, scope, tenant, todo[i:i + BATCH], res)
        say(f"  pushed {res['pushed']}/{len(todo)}")
    return res


def _check_parts(env):
    if not (HARNESS_RE.match(env["harness"]) and TYPE_RE.match(env["type"]) and ID_RE.match(env["id"])
            and YEAR_RE.match(envelope.year(env.get("created_at")))):
        raise ValueError("bad routing fields")


def _push_batch(client, scope, tenant, batch, res, held=None):
    dk = None
    held = {} if held is None else held

    def local_key(kid):
        if kid not in held:
            held[kid] = localkey.require(kid)
        return held[kid]

    try:
        dk = client.datakey(scope, tenant)
        sealed = []   # (key, created_at, raw bytes)
        for key, env in batch:
            if env.get("alg") == "none":
                rec = env.get("record")
                if not isinstance(rec, dict) or rec.get("id") != env["id"]:
                    res["skipped_invalid"] += 1
                    continue
                out = envelope.seal(rec, crypto.ALG, scope=scope, dk=dk)
            elif env.get("alg") == crypto.LOCAL_ALG:
                # a local at-rest object: open it with the local key, then seal it for the service (fail closed per object)
                try:
                    rec = envelope.open_envelope(env, local_key=local_key)
                except envelope.EnvelopeError as e:
                    res["failed"].append(f"{key.rsplit('/', 1)[-1]}: {e}")
                    continue
                if rec.get("id") != env["id"]:
                    res["skipped_invalid"] += 1
                    continue
                out = envelope.seal(rec, crypto.ALG, scope=scope, dk=dk)
            elif env.get("alg") == crypto.ALG:
                out = env
            else:
                res["skipped_invalid"] += 1
                continue
            raw = _wire(out)
            try:
                crypto.refuse_plaintext(raw)      # the hard gate: only ciphertext envelopes leave this process
            except crypto.CryptoError:
                res["refused_plaintext"] += 1
                continue
            sealed.append((key, out.get("created_at"), raw, out["kid"]))
        if not sealed:
            return
        items = [{"key": k, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "alg": crypto.ALG, "kid": kid,
                  "created_at": created} for k, created, raw, kid in sealed]
        results = client.put_urls(scope, items)
        commit = []
        for (key, created, raw, _), r in zip(sealed, results):
            if not r.get("ok"):
                res["failed"].append(f"{key.rsplit('/', 1)[-1]}: {r.get('status')} {r.get('error')}")
                continue
            if r.get("exists"):
                res["already_stored"] += 1
                continue
            try:
                client.upload(r["url"], r["headers"], raw)
            except StoreError as e:
                res["failed"].append(f"{key.rsplit('/', 1)[-1]}: {e}")
                continue
            commit.append({"key": key, "created_at": created})
        for j in range(0, len(commit), COMMIT_BATCH):
            for c, r in zip(commit[j:j + COMMIT_BATCH], client.commit(scope, commit[j:j + COMMIT_BATCH])):
                if r.get("ok"):
                    res["pushed"] += 1
                else:
                    res["failed"].append(f"{c['key'].rsplit('/', 1)[-1]}: commit {r.get('status')} {r.get('error')}")
    except StoreError as e:
        res["failed"].append(f"batch: {e}")
    finally:
        if dk:
            dk.wipe()
        for k in held.values():
            k.wipe()


# --------------------------------------------------------------------------------------------- pull

def pull(client, scope, outdir, tenant, type=None, since=None, say=lambda m: None, plaintext=False):
    """Download, verify and decrypt a scope. Objects are written re-encrypted under the local at-rest key (local-aesgcm-v1)
    unless plaintext=True (alg none). The local key is fetched before anything is downloaded."""
    if not SCOPE_RE.match(scope):
        raise ValueError("--scope must be a registry scope id (team_..., ent_... or grp_...)")
    lk = None
    if not plaintext:
        try:
            lk = localkey.get_or_create()
        except (localkey.LocalKeyError, OSError) as e:
            raise ValueError(f"cannot get the local at-rest key (use --plaintext to write unencrypted objects): {e}") from None
    res = {"written": 0, "already_local": 0, "failed": [], "listed": 0, "alg": "none" if plaintext else crypto.LOCAL_ALG}
    out = Path(outdir)
    out.mkdir(parents=True, mode=0o700, exist_ok=True)
    todo = []
    for row in client.list(scope, type, since):
        res["listed"] += 1
        try:
            dest = _dest(out, scope, row)
        except ValueError:
            res["failed"].append(f"{str(row.get('id'))[:12]}: unsafe routing fields from the service")
            continue
        if dest.exists():
            res["already_local"] += 1
            if not plaintext and capture._is_plaintext(dest):
                res["left_plaintext"] = res.get("left_plaintext", 0) + 1
        else:
            todo.append((row, dest))
    keys = {}    # wrapped_key -> DataKey, for this pull only
    try:
        for i in range(0, len(todo), BATCH):
            chunk = todo[i:i + BATCH]
            urls = client.get_urls(scope, [{"key": r["key"], "created_at": r["created_at"]} for r, _ in chunk])
            for (row, dest), u in zip(chunk, urls):
                try:
                    if not u.get("ok"):
                        raise StoreError(u.get("status"), u.get("error"), "get-url")
                    _pull_one(client, scope, tenant, row, out, dest, client.download(u["url"]), keys, lk)
                    res["written"] += 1
                except (StoreError, ValueError, envelope.EnvelopeError, crypto.CryptoError) as e:
                    res["failed"].append(f"{row['id'][:12]}: {e}")
            say(f"  pulled {res['written']}/{len(todo)}")
    finally:
        for k in keys.values():
            k.wipe()
        if lk:
            lk.wipe()
    return res


def _dest(out, scope, row):
    probe = {"scope": scope, "harness": row["harness"], "type": row["type"], "id": row["id"], "created_at": row.get("created_at")}
    _check_parts(probe)
    if row.get("created_at") in (None, "unknown"):
        probe["created_at"] = None
    return out / envelope.object_key(probe)


def _pull_one(client, scope, tenant, row, out, dest, raw, keys, lk=None):
    if hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise ValueError("sha256 does not match the index")
    env = json.loads(raw)
    crypto.check_shape(env)
    for f in ("id", "type", "harness"):
        if env[f] != row[f]:
            raise ValueError("object does not match its index entry")
    if env["scope"] != scope or (env["created_at"] or "unknown") != (row.get("created_at") or "unknown"):
        raise ValueError("object does not match its index entry")

    def key_for(e):
        k = keys.get(e["wrapped_key"])
        if k is None:
            k = keys[e["wrapped_key"]] = client.decrypt_key(scope, e["wrapped_key"], e["kid"], tenant)
        return k

    rec = envelope.open_envelope(env, key_for)
    if rec.get("id") != env["id"] or rec.get("type") != env["type"] or rec.get("harness") != env["harness"]:
        raise ValueError("decrypted record does not match its envelope")
    local = envelope.seal(rec, crypto.LOCAL_ALG if lk else "none", scope=scope, lk=lk)
    if dest != out / envelope.object_key(local):
        raise ValueError("record routing differs from the object key")
    capture._private_dirs(out, dest.parent)
    files.atomic_write(dest, json.dumps(local, ensure_ascii=False, sort_keys=True) + "\n", 0o600)

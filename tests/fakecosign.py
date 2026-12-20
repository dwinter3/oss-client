#!/usr/bin/env python3
"""A stand-in for cosign in tests. Its "signature" is sha256(public key text + NUL + blob), so a wrong key, a changed blob or a forged
signature fails exactly where the real tool would, and the flags the callers pass are checked. Calls are appended to $FAKE_COSIGN_LOG.
sign-blob with --key awskms:///X uses the key text in $FAKE_COSIGN_KEYTEXT (the public half that the matching client trusts)."""
import hashlib, os, sys

argv = sys.argv[1:]
with open(os.environ["FAKE_COSIGN_LOG"], "a") as fh:
    fh.write(" ".join(argv) + "\n")


def flag(name):
    return argv[argv.index(name) + 1] if name in argv else None


def mac(keytext, blob):
    return hashlib.sha256(keytext.encode() + b"\0" + blob).hexdigest()


cmd, blob_path = argv[0], argv[-1]
blob = open(blob_path, "rb").read()
if cmd == "verify-blob":
    if "--insecure-ignore-tlog=true" not in argv or not flag("--key") or not flag("--signature"):
        sys.exit("fakecosign: verify-blob needs --key, --signature and --insecure-ignore-tlog=true")
    keytext = open(flag("--key")).read()
    got = open(flag("--signature")).read().strip()
    if got != mac(keytext, blob):
        print("Error: invalid signature when validating ASN.1 encoded signature", file=sys.stderr)
        sys.exit(1)
    print("Verified OK", file=sys.stderr)
elif cmd == "sign-blob":
    if "--tlog-upload=false" not in argv or not (flag("--key") or "").startswith("awskms:///"):
        sys.exit("fakecosign: sign-blob needs --tlog-upload=false and an awskms:/// key")
    open(flag("--output-signature"), "w").write(mac(os.environ["FAKE_COSIGN_KEYTEXT"], blob) + "\n")
else:
    sys.exit("fakecosign: unknown command " + cmd)

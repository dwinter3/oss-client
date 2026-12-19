#!/bin/sh
# REL-PIPE-01: build the signed release of oss-client. Run by CodeBuild (ci/release.buildspec.yml) on a v* tag; runnable locally.
#
#   sh tools/release.sh --dry-run [--tag vX.Y.Z]   build the wheel and write SHA256SUMS in a temp dir; no signing, no publishing
#   sh tools/release.sh [--tag vX.Y.Z]             build, write SHA256SUMS, sign it with cosign through KMS, verify the signature with the
#                                                  public key in the repo, then `gh release create`
#
# Environment (names only; no key material and no secret value ever lives in the repo or in this script's output):
#   COSIGN_KMS_KEY   the signing key as a cosign KMS reference: awskms:///alias/<name> or awskms:///<key ARN>. Anything else is refused.
#   GH_TOKEN         token for `gh release create` (CodeBuild injects it from Secrets Manager).
#   RELEASE_TAG      the tag (else --tag, else CODEBUILD_WEBHOOK_TRIGGER=tag/<tag>). Must equal v + the pyproject version.
#   RELEASE_REPO     owner/name for gh (default dwinter3/oss-client).
#   RELEASE_PUBKEY   public key to check our own signature with (default oss/release_key.pub, the key `oss update` trusts).
#   RELEASE_OUT      output directory (default: a new temp dir).
# Fails closed: any error stops the script before anything is published. Never curl|sh, never prints a token.
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
dry=0
tag=${RELEASE_TAG:-}
while [ $# -gt 0 ]; do
    case $1 in
        --dry-run) dry=1 ;;
        --tag) shift; tag=${1:-} ;;
        *) echo "release.sh: unknown argument $1" >&2; exit 2 ;;
    esac
    shift
done
if [ -z "$tag" ]; then
    case ${CODEBUILD_WEBHOOK_TRIGGER:-} in tag/*) tag=${CODEBUILD_WEBHOOK_TRIGGER#tag/} ;; esac
fi

version=$(python3 -c "import tomllib;print(tomllib.load(open('$root/pyproject.toml','rb'))['project']['version'])")
[ -n "$tag" ] || { [ "$dry" = 1 ] && tag="v$version"; }
[ -n "$tag" ] || { echo "release.sh: no tag (pass --tag, or set RELEASE_TAG)" >&2; exit 2; }
[ "v$version" = "$tag" ] || { echo "release.sh: tag $tag does not match pyproject version $version" >&2; exit 1; }

repo=${RELEASE_REPO:-dwinter3/oss-client}
pubkey=${RELEASE_PUBKEY:-$root/oss/release_key.pub}
out=${RELEASE_OUT:-$(mktemp -d "${TMPDIR:-/tmp}/oss-release.XXXXXX")}
mkdir -p "$out"

if [ "$dry" = 0 ]; then   # every precondition is checked before the build, so a misconfigured project fails in seconds
    case ${COSIGN_KMS_KEY:-} in
        awskms:///?*) ;;
        *) echo "release.sh: COSIGN_KMS_KEY must be an awskms:/// reference (alias or ARN); a key file is refused" >&2; exit 1 ;;
    esac
    [ -n "${GH_TOKEN:-}" ] || { echo "release.sh: GH_TOKEN is not set" >&2; exit 1; }
    grep -q "BEGIN PUBLIC KEY" "$pubkey" 2>/dev/null || { echo "release.sh: no public key at $pubkey; cannot check our own signature" >&2; exit 1; }
fi

cd "$root"
uv build --wheel --out-dir "$out"
set -- "$out"/oss_client-*.whl
[ $# = 1 ] && [ -f "$1" ] || { echo "release.sh: expected exactly one wheel in $out" >&2; exit 1; }
wheel=$1
name=$(basename "$wheel")
if command -v sha256sum >/dev/null 2>&1; then digest=$(sha256sum "$wheel" | cut -d' ' -f1); else digest=$(shasum -a 256 "$wheel" | cut -d' ' -f1); fi
printf '%s  %s\n' "$digest" "$name" > "$out/SHA256SUMS"
echo "release.sh: $name sha256 $digest"

if [ "$dry" = 1 ]; then
    echo "release.sh: dry run: built $name and wrote $out/SHA256SUMS; not signing, not publishing $tag to $repo"
    exit 0
fi

rm -f "$out/SHA256SUMS.sig"
cosign sign-blob --yes --key "$COSIGN_KMS_KEY" --tlog-upload=false --output-signature "$out/SHA256SUMS.sig" "$out/SHA256SUMS"
[ -s "$out/SHA256SUMS.sig" ] || { echo "release.sh: cosign wrote no signature" >&2; exit 1; }
# Our own check, with the key a client trusts. A KMS key that is not the one built into the client would publish a release nobody can verify.
cosign verify-blob --key "$pubkey" --signature "$out/SHA256SUMS.sig" --insecure-ignore-tlog=true "$out/SHA256SUMS"
gh release create "$tag" "$wheel" "$out/SHA256SUMS" "$out/SHA256SUMS.sig" --repo "$repo" --title "oss $tag" \
    --notes "Signed client release. Verify: cosign verify-blob --key oss/release_key.pub --signature SHA256SUMS.sig --insecure-ignore-tlog=true SHA256SUMS, then sha256sum -c SHA256SUMS"
echo "release.sh: published $tag to $repo"

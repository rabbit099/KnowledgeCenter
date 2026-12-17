#!/usr/bin/env bash
# Build an offline bundle of ALL images a server needs (docs: deployment-operations.md,
# "Offline server"). Run on a machine with internet access and `docker login ghcr.io`.
#
#   scripts/offline_bundle.sh <version> <image-prefix> [output-dir]
#   e.g. scripts/offline_bundle.sh 1.2.0 ghcr.io/acme/baza-wiedzy
#   scripts/offline_bundle.sh --files-only <version> [output-dir]   (release files only, no Docker)
#
# Besides the images it writes baza-wiedzy-release-<version>.tar.gz: the files of git tag
# v<version> (git archive, so exactly the release) with RELEASE (version and commit) and
# RELEASE.sha256 (every file). update.sh on an offline server refuses release files that
# differ from it (ADR-043), as it refuses a git checkout that is not at the tag.
#
# The list comes from docker-compose.yml (including the optional antivirus profile), so it
# always matches the Compose file of this version: <prefix>-{app,worker,db,proxy}:<version>,
# redis and clamav pinned by digest. Output: baza-wiedzy-images-<version>.tar, its SHA-256 and
# the list of image references with their digests.
set -euo pipefail

FILES_ONLY=0
if [ "${1:-}" = "--files-only" ]; then FILES_ONLY=1; shift; fi
VERSION="${1:?usage: offline_bundle.sh <version> <image-prefix> [output-dir]}"
if [ "$FILES_ONLY" = 1 ]; then
    OUT="${2:-.}"
else
    PREFIX="${2:?usage: offline_bundle.sh <version> <image-prefix> [output-dir]}"
    OUT="${3:-.}"
fi
# Testing only: OFFLINE_BUNDLE_NO_PULL=1 uses images already present locally (no registry).
NO_PULL="${OFFLINE_BUNDLE_NO_PULL:-0}"
cd "$(dirname "$0")/.."
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"

release_files() {  # the release tree of tag v$VERSION with RELEASE and RELEASE.sha256
    local commit tmp tree archive
    commit="$(git rev-parse --verify --quiet "v$VERSION^{commit}")" \
        || { echo "no git tag v$VERSION in this repository (git fetch --tags)" >&2; exit 2; }
    tmp="$(mktemp -d)"
    tree="$tmp/baza-wiedzy-$VERSION"
    mkdir "$tree"
    git archive --format=tar "v$VERSION" | tar -x -C "$tree"
    printf '%s %s\n' "$VERSION" "$commit" > "$tree/RELEASE"
    (cd "$tree" && find . -type f -printf '%P\n' | LC_ALL=C sort | xargs -d '\n' sha256sum) > "$tmp/sums"
    mv "$tmp/sums" "$tree/RELEASE.sha256"
    archive="$OUT/baza-wiedzy-release-$VERSION.tar.gz"
    tar -C "$tmp" --owner=0 --group=0 --numeric-owner -czf "$archive" "baza-wiedzy-$VERSION"
    rm -r "$tmp"
    (cd "$OUT" && sha256sum "$(basename "$archive")" > "$(basename "$archive").sha256")
    echo "==> release files: $archive ($(awk 'END { print NR }' < <(tar -tzf "$archive")) entries)"
}
release_files
[ "$FILES_ONLY" = 0 ] || exit 0

# Dummy secrets only satisfy the required variables; nothing is started.
mapfile -t IMAGES < <(
    IMAGE_PREFIX="$PREFIX" APP_VERSION="$VERSION" POSTGRES_PASSWORD=x APP_DB_PASSWORD=x \
    REDIS_PASSWORD=x SECRET_KEY=x \
    docker compose -f docker-compose.yml --env-file /dev/null --profile antivirus config --images \
        | sort -u  # worker and ocr-worker share one image
)

SAVE=()
for ref in "${IMAGES[@]}"; do
    if [ "$NO_PULL" = "1" ]; then
        docker image inspect "$ref" >/dev/null
    else
        echo "==> pull $ref"
        docker pull --platform linux/amd64 -q "$ref" >/dev/null
    fi
    # Save by tag (name:tag). A reference saved only by digest loses its name on `docker load`;
    # saved by tag it can still be resolved by the pinned digest after loading.
    tag_ref="${ref%@*}"
    [ "$tag_ref" != "$ref" ] && docker tag "$ref" "$tag_ref"
    SAVE+=("$tag_ref")
done

TAR="$OUT/baza-wiedzy-images-$VERSION.tar"
LIST="$OUT/baza-wiedzy-images-$VERSION.txt"
echo "==> save ${#SAVE[@]} images to $TAR"
docker save -o "$TAR" "${SAVE[@]}"
{
    for ref in "${IMAGES[@]}"; do
        echo "$ref $(docker image inspect --format '{{.Id}}' "$ref")"
    done
} > "$LIST"
(cd "$OUT" && sha256sum "$(basename "$TAR")" > "$(basename "$TAR").sha256")
echo "==> done:"
ls -l "$TAR" "$TAR.sha256" "$LIST" "$OUT/baza-wiedzy-release-$VERSION.tar.gz" "$OUT/baza-wiedzy-release-$VERSION.tar.gz.sha256"

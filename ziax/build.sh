#!/bin/bash
# Builds IMAGE (source.env): the upstream Quay image BASE_IMAGE with the files that FORK_COMMIT, a commit of this
# repository, changes since BASE_COMMIT written over it (Containerfile). The result is upstream's own build plus our
# changes. Nothing upstream compiled or bundled (the web UI, config-tool, Python wheels) is rebuilt, so only changed
# Python modules and Jinja templates can be carried this way. This repository's own tooling, ziax/ and .teamcity/, is
# not part of the image.
#
# FORK_COMMIT is the commit to build, HEAD unless set. Only committed
# changes are built.
#
# stage.sh, check-base.sh and smoke.sh do the work the Tekton build shares (master's .tekton/); this runs them with a
# container engine.
#
# PUSH=false, the default, builds and smoke-tests the image and pushes nothing. PUSH=true also publishes it as
# IMAGE:<BASE_VERSION>-<first 12 hex of FORK_COMMIT>, once: a tag that already exists is never pushed over, because
# man1-prod1's Quay Subscription pins the digest the tag was first published with, and quay.io garbage-collects a
# digest that no tag names.
#
# Needs git, python3 and docker. CONTAINER_ENGINE=podman builds and smoke-tests too, but only docker publishes: the
# image goes to the registry from the Docker daemon, through skopeo (pinned, run as a container) converting it to a
# single OCI manifest. Publishing needs a quay.io login in REGISTRY_AUTH_FILE.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=images/quay/source.env
. "$HERE/source.env"
PUSH="${PUSH:-false}"
ENGINE="${CONTAINER_ENGINE:-docker}"

fail() {
  echo "$*" >&2
  exit 1
}
REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
export FORK_COMMIT="${FORK_COMMIT:-$(git -C "$REPO" rev-parse HEAD)}"

TAG="$BASE_VERSION-${FORK_COMMIT:0:12}"
# A name of this build's own in the Docker daemon the agents share, removed when the build ends.
LOCAL="localhost/ziax-quay-build:$(date +%s)-$$"
WORK="$(mktemp -d)"
cleanup() {
  "$ENGINE" image rm "$LOCAL" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

# 1 and 2. The commit, which must be built on BASE_COMMIT, and the files it changes, in WORK/context/overlay
#    (stage.sh).
"$HERE/stage.sh" "$WORK"

# 3. BASE_IMAGE must hold BASE_COMMIT's version of each of those files (check-base.sh, run in BASE_IMAGE).
"$ENGINE" pull -q "$BASE_IMAGE" >/dev/null
"$ENGINE" run --rm -i --entrypoint /bin/sh "$BASE_IMAGE" -c "$(cat "$HERE/check-base.sh")" < "$WORK/base.sha256"

# 4. The image.
progress=()
[ "$ENGINE" = docker ] && progress=(--progress=plain)
"$ENGINE" build "${progress[@]}" \
  --file "$HERE/Containerfile" \
  --build-arg "BASE_IMAGE=$BASE_IMAGE" \
  --label "org.opencontainers.image.source=$SOURCE_URL" \
  --label "org.opencontainers.image.revision=$FORK_COMMIT" \
  --label "org.opencontainers.image.version=$TAG" \
  --label "org.opencontainers.image.base.name=$BASE_IMAGE" \
  --label "ltd.ziax.quay.base-commit=$BASE_COMMIT" \
  --tag "$LOCAL" \
  "$WORK/context"

# 5. The smoke test (smoke.sh), run as OpenShift runs Quay: an arbitrary user in group 0. SMOKE_UID overrides the user
#    for rootless podman, which maps too few IDs for OpenShift's.
"$ENGINE" run --rm --user "${SMOKE_UID:-1000690000}:0" --entrypoint /bin/bash "$LOCAL" -c "$(cat "$HERE/smoke.sh")"

if [ "$PUSH" != true ]; then
  echo "PUSH=$PUSH: $IMAGE:$TAG was built and tested, and is not pushed"
  exit 0
fi

# 6. Publish, once per tag.
[ "$ENGINE" = docker ] || fail "Only CONTAINER_ENGINE=docker publishes"
AUTH_FILE="${REGISTRY_AUTH_FILE:-${DOCKER_CONFIG:-$HOME/.docker}/config.json}"
[ -f "$AUTH_FILE" ] || fail "PUSH=true needs a registry login in $AUTH_FILE"
# By version alone: upstream rebuilds this tag every day or two and quay.io garbage-collects the digests it leaves,
# so a digest pinned here stops resolving within weeks (the one okd/build.sh pins was gone by 2026-11-15).
SKOPEO_IMAGE=quay.io/skopeo/stable:v1.22.3
skopeo() {
  local -r socket="${DOCKER_HOST:-unix:///var/run/docker.sock}"
  docker run --rm \
    -v "${socket#unix://}:/var/run/docker.sock" \
    -v "$AUTH_FILE:/auth.json:ro" \
    "$SKOPEO_IMAGE" "$@"
}
status_text() {
  echo "$1"
  if [ -n "${TEAMCITY_VERSION:-}" ]; then echo "##teamcity[buildStatus text='{build.status.text}; $1']"; fi
}

# Pulled first, so its pull progress never mixes into an inspect's output.
docker pull -q "$SKOPEO_IMAGE" >/dev/null
if lookup="$(skopeo inspect --authfile /auth.json "docker://$IMAGE:$TAG" 2>"$WORK/lookup.err")"; then
  # Published already: it must be this fork commit over this base, and stays as it is.
  digest="$(python3 -I -c '
import json, sys
d = json.load(sys.stdin)
labels = d.get("Labels") or {}
revision = labels.get("org.opencontainers.image.revision")
base = labels.get("org.opencontainers.image.base.name")
same = (revision, base) == (sys.argv[1], sys.argv[2])
print(d["Digest"] if same else "")' "$FORK_COMMIT" "$BASE_IMAGE" <<<"$lookup")"
  [ -n "$digest" ] || fail "$IMAGE:$TAG exists but is not $FORK_COMMIT over $BASE_IMAGE; it is never pushed over"
  status_text "$IMAGE:$TAG was published already, as $IMAGE@$digest; left as it is"
  exit 0
elif ! grep -q -i 'manifest unknown' "$WORK/lookup.err"; then
  fail "Could not look $IMAGE:$TAG up: $(cat "$WORK/lookup.err")"
fi

skopeo copy --authfile /auth.json --format oci "docker-daemon:$LOCAL" "docker://$IMAGE:$TAG"
media_type="$(skopeo inspect --authfile /auth.json --raw "docker://$IMAGE:$TAG" |
  python3 -I -c 'import json, sys; print(json.load(sys.stdin).get("mediaType", ""))')"
[ "$media_type" = application/vnd.oci.image.manifest.v1+json ] ||
  fail "$IMAGE:$TAG was pushed as $media_type, not a single OCI manifest"
digest="$(skopeo inspect --authfile /auth.json --format '{{.Digest}}' "docker://$IMAGE:$TAG")"
status_text "published $IMAGE:$TAG as $IMAGE@$digest"

#!/bin/bash
# Stages a build of IMAGE (source.env) in WORK, the directory given, for the Containerfile: WORK/context/overlay holds
# the files FORK_COMMIT changes since BASE_COMMIT, which the Containerfile writes over BASE_IMAGE, and WORK/base.sha256
# the checksum of BASE_COMMIT's version of each, for check-base.sh to check BASE_IMAGE against. build.sh runs it, and so
# does the Tekton build (master's .tekton/), each then building, checking and smoke-testing the image its own way.
#
# FORK_COMMIT is the commit to build, HEAD unless set. Only committed changes are staged. Needs git and this branch's
# history back to BASE_COMMIT.
set -euo pipefail

WORK="${1:?usage: stage.sh WORK}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=ziax/source.env
. "$HERE/source.env"

fail() {
  echo "$*" >&2
  exit 1
}
REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
FORK_COMMIT="${FORK_COMMIT:-$(git -C "$REPO" rev-parse HEAD)}"
for name in BASE_IMAGE BASE_VERSION BASE_COMMIT SOURCE_URL FORK_COMMIT IMAGE; do
  [ -n "${!name:-}" ] || fail "source.env does not set $name"
done
[[ "$BASE_COMMIT" =~ ^[0-9a-f]{40}$ && "$FORK_COMMIT" =~ ^[0-9a-f]{40}$ ]] ||
  fail "BASE_COMMIT and FORK_COMMIT must be full commit hashes"
[[ "$BASE_IMAGE" =~ ^[^:@]+@sha256:[0-9a-f]{64}$ ]] || fail "BASE_IMAGE must be pinned by digest alone"

# 1. The commit, which must be built on BASE_COMMIT. A checkout without BASE_COMMIT is too shallow to tell.
for commit in "$BASE_COMMIT" "$FORK_COMMIT"; do
  git -C "$REPO" cat-file -e "$commit^{commit}" 2>/dev/null ||
    fail "$commit is not in this checkout: a build needs this branch's history back to BASE_COMMIT"
done
git -C "$REPO" merge-base --is-ancestor "$BASE_COMMIT" "$FORK_COMMIT" ||
  fail "FORK_COMMIT $FORK_COMMIT is not built on BASE_COMMIT $BASE_COMMIT"
if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
  echo "The checkout has uncommitted changes. They are not built: the image takes $FORK_COMMIT's files"
fi

# 2. What it changes. This repository's tooling and tests stay out of the image. Anything else but a changed Python
#    module or Jinja template needs a full build of upstream's Containerfile, which this is not.
files=()
refused=()
while IFS=$'\t' read -r status path; do
  case "$path" in
    ziax/* | .teamcity/* | .tekton/* | test/* | */test/* | */conftest.py | *_test.py) continue ;;
  esac
  case "$status:$path" in
    *:config-tool/* | *:web/* | *:static/*) refused+=("$status $path") ;;
    M:*.py | M:*.jnj) files+=("$path") ;;
    *) refused+=("$status $path") ;;
  esac
done < <(git -C "$REPO" diff --name-status --no-renames "$BASE_COMMIT" "$FORK_COMMIT")
if [ "${#refused[@]}" -gt 0 ]; then
  echo "Only changed Python modules and Jinja templates can be written over the upstream image. Not these:" >&2
  printf '  %s\n' "${refused[@]}" >&2
  exit 1
fi
[ "${#files[@]}" -gt 0 ] || fail "FORK_COMMIT changes nothing the image runs"
echo "$FORK_COMMIT changes, since $BASE_COMMIT:"
printf '  %s\n' "${files[@]}"

mkdir -p "$WORK/context/overlay"
git -C "$REPO" archive "$FORK_COMMIT" -- "${files[@]}" | tar -x -C "$WORK/context/overlay"
for f in "${files[@]}"; do
  printf '%s  %s\n' "$(git -C "$REPO" show "$BASE_COMMIT:$f" | sha256sum | cut -d' ' -f1)" "$f"
done > "$WORK/base.sha256"

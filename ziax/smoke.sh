#!/bin/bash
# The smoke test, run in the built image as OpenShift runs Quay: an arbitrary user in group 0, so a file or directory
# that lost its group-write bit fails it. render writes a config.yaml of $1, renders Quay's nginx configuration from it
# with the image's own conf/init/nginx_conf_create.py, as the image does when it boots, checks the result with nginx -t,
# and prints the blob location. build.sh and the Tekton build both run it.
set -euo pipefail
cd /quay-registry

fail() {
  echo "$*" >&2
  exit 1
}
render() {
  printf '%s\n' "$1" > conf/stack/config.yaml
  python conf/init/nginx_conf_create.py
  nginx -t -q -c /quay-registry/conf/nginx/nginx.conf
  sed -n '/blobs\/ {/,/^}/p' conf/nginx/server-base.conf
}

with="$(render 'BLOB_UPLOAD_CLIENT_BODY_BUFFER_SIZE: 4m')"
grep -q -x '    client_body_buffer_size 4m;' <<<"$with" ||
  fail "$(printf 'BLOB_UPLOAD_CLIENT_BODY_BUFFER_SIZE did not reach the blob location:\n%s' "$with")"
without="$(render 'SERVER_HOSTNAME: smoke.invalid')"
if grep -q client_body_buffer_size <<<"$without"; then
  fail "client_body_buffer_size is rendered although config.yaml does not set BLOB_UPLOAD_CLIENT_BODY_BUFFER_SIZE"
fi
echo "Smoke test passed: nginx -t accepts the rendered configuration, and the blob location gets" \
  "client_body_buffer_size exactly when config.yaml sets BLOB_UPLOAD_CLIENT_BODY_BUFFER_SIZE"

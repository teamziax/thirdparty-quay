# quay.io/ziax/quay

This branch prepares Ziax's Quay: upstream's image, with this branch's changes written over it. To deploy this build on `cr.ziax.ltd` after the matching operator upgrade, cluster-configuration's `project-quay` Subscription names it in `RELATED_IMAGE_COMPONENT_QUAY` (`components/operators/base/quay/project-quay.yaml`). The fork is temporary. It carries changes until a Quay release has them, and then the override goes.

## What this branch changes

The upload fix carried from our 3.18.1 branch adds `BLOB_UPLOAD_CLIENT_BODY_BUFFER_SIZE`, which Quay renders as nginx's `client_body_buffer_size` in the blob-upload location ([PROJQUAY-2855](https://redhat.atlassian.net/browse/PROJQUAY-2855), *Slow uploads when using HTTP2*). man1-prod1's `config.yaml` sets it to `4m`.

- **Why.** Quay streams blob uploads to its registry workers unbuffered. For an HTTP/2 upload, nginx then makes the stream's flow-control window as large as its body buffer, 64 KiB by default, so a client can send only 64 KiB per round trip: 0.85 MB/s from the TeamCity agents, 77 ms away, against 14 MB/s over HTTP/1.1.
- **Tested.** This image with `4m`, behind a simulated 77 ms link capped at 14 MB/s, took HTTP/2 uploads from 0.82 MB/s to 13.13 MB/s, the same as HTTP/1.1 (13.11 MB/s). Each upload in flight holds up to that much nginx memory.
- **Upstream.** The same change, with tests, is on `bruce/blob-upload-client-body-buffer-size`, based on master and following upstream's #7714 (`BLOB_UPLOAD_CLIENT_BODY_TIMEOUT`), for an upstream pull request.

The metrics pusher (`util/metrics/prometheus.py`) sends every push through one urllib opener, instead of the new one that prometheus_client's default handler builds per push.

- **Why.** In the idle gevent processes, the four gunicorn masters and the secscan and blobstream workers, the per-push openers leaked: about 14 MiB a day per process, linear, from the day each pod started. Each opener and its handlers form a reference cycle, and on Python 3.12 the cycle holds an SSLContext loaded with the CA bundle. Now and then a collection runs mid-push, while the opener is still in use, and moves it to the oldest generation, which those processes never collect (0 full collections in 4 days). The busy registry and web workers did collect it and stayed flat. On 2026-12-23 a quay-app pod reached its 8 GiB limit after 5 days and was OOMKilled during a push.
- **Tested.** This image's own pusher, run under gevent at one push per 2 ms, so that 20,160 pushes stand for a week: RSS rose 10.8 MiB per simulated day, and stuck objects in the oldest generation grew to 6,000. With the shared opener, RSS levels off at 211.6 MiB from the second simulated day, with no objects stuck. `util/metrics/test/test_prometheus.py` checks that pushes reach the gateway without building an opener.

## How it is built

On Tekton, in vin1-game1's `ziax-ci` (cluster-configuration's `components/tekton`): a pull request into a
`ziax/<version>` branch builds and tests the image, and a push to one also publishes it. The pipeline is on `master`,
the default branch, in `.tekton/ziax-quay-*.yaml` and `.tekton/pipelines/ziax-quay-image.yaml`, since
Pipelines-as-Code reads every definition from there. It runs this branch's `stage.sh`, `check-base.sh` and `smoke.sh`,
and takes `BASE_IMAGE` and `IMAGE` from this branch's `source.env`. `build.sh` runs the same three scripts by hand with
a container engine (*Building and publishing by hand*). TeamCity's *Third-Party / Quay* built it until December 2026,
when that project was retired. `source.env` pins what it builds on:

- `BASE_IMAGE`: upstream's `quay.io/projectquay/quay:3.18.4` for linux/amd64, by digest.
- `BASE_COMMIT`: the commit that image was built from. The published 3.18.4 image includes backports after the tag. On 18 December 2026, all 75 of the differing files found in the image matched one release-branch commit, `028f7fa9`. `find-base-commit.sh` finds it (see *Upgrading Quay*).

Each build:

1. Checks that the commit being built descends from `BASE_COMMIT` (`stage.sh`).
2. Lists what the commit changes since then (`stage.sh`). `ziax/` and tests are not part of the image. Only changed Python modules and Jinja templates can be carried, and not under `config-tool/`, `web/` or `static/`, which upstream's build compiles or bundles. Anything else fails the build, because it needs a full build of upstream's Containerfile.
3. Checks that `BASE_IMAGE` holds `BASE_COMMIT`'s version of each of those files (`check-base.sh`, run in it).
4. Writes each file's content into the base image's file (`Containerfile`), so every owner and mode bit stays as upstream set it. OpenShift runs Quay as an arbitrary user in group 0, which relies on the group-write bits on `conf/`.
5. Smoke-tests the image as such a user (`smoke.sh`, run in it). It renders Quay's nginx configuration with the image's own generator, as the image does at boot, runs `nginx -t`, and checks that the blob location gets `client_body_buffer_size` exactly when `config.yaml` sets it.
6. On a push, or with `build.sh`'s `PUSH=true`, publishes the image as `quay.io/ziax/quay:<BASE_VERSION>-<first 12 hex of the commit>`, a single OCI manifest pushed with skopeo, and prints its digest. A tag is published once and never pushed over: the Subscription pins the digest, and quay.io garbage-collects a digest that no tag names. If the tag already holds this commit over this base, it reports its digest and succeeds.

man1-prod1 moves to a new image only when cluster-configuration's Subscription names its digest.

### Building and publishing by hand

On a machine with Docker (`build.sh` publishes from the Docker daemon, through skopeo run as a container), git and
python3, from a full clone, since `build.sh` needs the branch's history back to `BASE_COMMIT`:

```sh
git clone https://github.com/teamziax/thirdparty-quay && cd thirdparty-quay
git checkout ziax/3.18.4          # the branch to publish, ziax/<version> after a bump

# Build and test only, pushing nothing. Rootless podman builds and tests too, but doesn't publish:
#   CONTAINER_ENGINE=podman SMOKE_UID=12345 ziax/build.sh
ziax/build.sh

# Publish. A Docker config of the run's own, so that docker login writes the login into config.json, where the skopeo
# container reads it, and not into a credential helper (Docker Desktop's keychain) it can't reach.
export DOCKER_CONFIG="$(mktemp -d)"
[ -d "$HOME/.docker/cli-plugins" ] && ln -s "$HOME/.docker/cli-plugins" "$DOCKER_CONFIG/cli-plugins"
docker login quay.io --username 'ziax+<robot>'   # the robot's token at the prompt
PUSH=true ziax/build.sh
docker logout quay.io; rm -rf "$DOCKER_CONFIG"; unset DOCKER_CONFIG
```

The login is the quay.io robot with write on `quay.io/ziax/quay` that TeamCity's build used, set up on 2026-11-15:
quay.io, organization `ziax`, *Robot Accounts*, where an administrator of the organization can read its name and token,
or regenerate the token. The last line `build.sh` prints names the digest to put in `RELATED_IMAGE_COMPONENT_QUAY`.

**How Tekton runs it.** The build pods on vin1-game1 have buildah but no container runtime, so buildah runs
`check-base.sh` and `smoke.sh` in containers of its own, as it runs a `RUN` step, with the smoke test's user 12345 in
group 0, inside the range buildah maps. The run publishes with `quay-io-quay-push`, a quay.io robot that may write to
`ziax/quay` alone. A run for a commit whose `ziax/` has no `stage.sh` fails at its first step; build that one with
`build.sh`.

## Changing it

- **Another change.** Commit it to a branch named `ziax/3.18.4-<topic>` and open a pull request into `ziax/3.18.4`, whose run builds and tests it. To try it on a cluster first, publish it by hand (*Building and publishing by hand*). Merging it publishes the merge commit's image. Put the digest that run reports (its `image` result, or the last line of its log) into `RELATED_IMAGE_COMPONENT_QUAY` in cluster-configuration.
- **Upgrading Quay.** The operator migrates the database only when its own version changes, and it migrates with whatever image the override names. With the override still in place, an operator upgrade would run the old release's migrations, record the new version, and never run the new ones. So, in this order:
  1. In cluster-configuration, remove `RELATED_IMAGE_COMPONENT_QUAY` from the Subscription, so the operator goes back to upstream's image of its own version.
  2. Approve the operator's upgrade, which runs the new release's migrations with upstream's image.
  3. Find the commit the new upstream image was built from: `ziax/find-base-commit.sh quay.io/projectquay/quay@sha256:<new digest> upstream/redhat-<x.y> v<new version>`, after fetching upstream's branch and tags. Branch `ziax/<new version>` from it, carry this branch's commits over, and set the `BASE_` values. Pushing the branch publishes its image (*How it is built*). Then put that image's digest back in the Subscription.

## Private R2 storage and signed layer redirects

The R2 extension is opt-in. Deploy the Worker and verify signed downloads
before switching storage. Upgrade the operator on the original backend first.
Changing the image alone leaves the existing RadosGWStorage backend in use.

Keep the existing storage location ID and root path. This example uses
`rgw`. Mount a dedicated Ed25519 private key in PKCS#8 PEM format as
`quay-blobs.pem` alongside `config.yaml`. The Worker needs its public key
in base64-encoded DER SubjectPublicKeyInfo format and a
binding to this same private bucket. Store actual credentials in the config
bundle secret. Give Quay its own bucket-scoped R2 credentials for reads,
writes, multipart upload management and deletes.

```yaml
DISTRIBUTED_STORAGE_CONFIG:
  rgw:
    - CloudFlareStorage
    - r2_account_id: "<account ID>"
      s3_bucket: "<bucket>"
      s3_access_key: "<R2 access key ID>"
      s3_secret_key: "<R2 secret access key>"
      storage_path: /datastorage/registry
      cloudflare_domain: blobs.example.org
      cloudflare_privatekey_filename: quay-blobs.pem
DISTRIBUTED_STORAGE_PREFERENCE: [rgw]
DISTRIBUTED_STORAGE_DEFAULT_LOCATIONS: [rgw]
FEATURE_PROXY_STORAGE: false
```

The image's config-tool recognizes the CloudFlareStorage fields. The fork
selects R2 only when r2_account_id is present. For authenticated OCI blob
pulls, Quay signs the absolute URL through the expires parameter in
`https://<host>/v1/<algorithm>/<digest>?size=<bytes>&expires=<unix>&signature=<base64url>`.
Sign the ASCII URL directly with Ed25519. Encode the 64-byte signature
as 86 unpadded base64url characters. Deploy and verify the corresponding
Worker public key before enabling these redirects.
The URL lasts at most 60 seconds. Legacy keys and layers larger than
20 GiB stream through Quay. Pushes still use the standard registry protocol.

After verifying a duplicate or completing a server-side copy, the S3
drivers queue one cleanup job per staging object in the blob transaction.
Splitting a staging object into multiple copy ranges adds no extra jobs.
Client-side assembly and explicit cancellation retain their inline cleanup.

Run `chunkcleanupworker` on a writable registry with the upload location
configured. Monitor queue depth and retries, especially during upgrades.
Drain pending jobs before rolling back to a Swift-only worker.
`CLEAN_BLOB_UPLOAD_FOLDER` controls only the periodic sweep of old staging
objects. Leave it enabled to catch orphaned objects. The queue tolerates
objects already removed by the sweep. Expiry of tracked uploads and cleanup
of incomplete multipart uploads run separately.

The R2 driver reads up to 8 MiB before starting a staging write. It skips
empty requests and uses one PutObject for smaller bodies. It also uses
PutObject for exactly 8 MiB when the range declares that size. Otherwise
it uploads up to two 8 MiB parts concurrently per request. Budget
for 16 MiB of part data per active multipart writer plus SDK, nginx and
application overhead. Hashing and decompression still follow input order.
An incomplete upload never advances the recorded offset.

Test uniform and uneven PATCH sizes against a disposable R2 bucket. R2
requires equal non-final multipart sizes. Incompatible uploads stream back
through Quay for reassembly, so budget for that extra traffic.

Before a later operator upgrade, switch back to stock-compatible
RadosGWStorage on the same R2 bucket and prefix with the account S3
endpoint, SigV4 and region `auto`. Rehearse pushes and pulls and pause writes
during migration. Upstream Quay cannot consume the R2-specific settings.

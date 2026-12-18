# quay.io/ziax/quay

This branch prepares Ziax's Quay: upstream's image, with this branch's changes written over it. To deploy this build on `cr.ziax.ltd` after the matching operator upgrade, cluster-configuration's `project-quay` Subscription names it in `RELATED_IMAGE_COMPONENT_QUAY` (`components/operators/base/quay/project-quay.yaml`). Keep the override until upstream can provide both the required upload performance and private layer delivery, or migrate off the custom driver first.

## What this branch changes

The upload fix carried from our 3.18.1 branch adds `BLOB_UPLOAD_CLIENT_BODY_BUFFER_SIZE`, which Quay renders as nginx's `client_body_buffer_size` in the blob-upload location ([PROJQUAY-2855](https://redhat.atlassian.net/browse/PROJQUAY-2855), *Slow uploads when using HTTP2*). man1-prod1's `config.yaml` sets it to `4m`.

- **Why.** Quay streams blob uploads to its registry workers unbuffered. For an HTTP/2 upload, nginx then makes the stream's flow-control window as large as its body buffer, 64 KiB by default, so a client can send only 64 KiB per round trip: 0.85 MB/s from the TeamCity agents, 77 ms away, against 14 MB/s over HTTP/1.1.
- **Tested.** This image with `4m`, behind a simulated 77 ms link capped at 14 MB/s, took HTTP/2 uploads from 0.82 MB/s to 13.13 MB/s, the same as HTTP/1.1 (13.11 MB/s). Each upload in flight holds up to that much nginx memory.
- **Upstream.** The same change, with tests, is on `bruce/blob-upload-client-body-buffer-size`, based on master and following upstream's #7714 (`BLOB_UPLOAD_CLIENT_BODY_TIMEOUT`), for an upstream pull request.

The optional [B2 driver and blob Worker](blob-worker/README.md) add private layer downloads.
An existing RGW deployment continues using its original driver. A registry using the B2
extension must switch back to the standard RadosGWStorage configuration for the same B2
bucket before removing the image override for a future operator upgrade. Test that
transition in a rehearsal. Stock Quay cannot interpret our extended CloudFlareStorage fields.

## How it is built

By hand, at each Quay bump: `build.sh`, run on a machine with Docker, builds the image, tests it and publishes it. It
built on TeamCity's *Third-Party / Quay* for every push to a `ziax/*` branch until December 2026, when that project was
retired. `source.env` pins what it builds on:

- `BASE_IMAGE`: upstream's `quay.io/projectquay/quay:3.18.4` for linux/amd64, by digest.
- `BASE_COMMIT`: the commit that image was built from. The published 3.18.4 image includes backports after the tag. On 18 December 2026, all 75 of the differing files found in the image matched one release-branch commit, `028f7fa9`. `find-base-commit.sh` finds it (see *Upgrading Quay*).

`build.sh`:

1. Checks that the commit being built descends from `BASE_COMMIT`.
2. Lists what the commit changes since then. `ziax/` and tests are not part of the image. Only changed Python modules and Jinja templates can be carried, and not under `config-tool/`, `web/` or `static/`, which upstream's build compiles or bundles. Anything else fails the build, because it needs a full build of upstream's Containerfile.
3. Checks that `BASE_IMAGE` holds `BASE_COMMIT`'s version of each of those files.
4. Writes each file's content into the base image's file (`Containerfile`), so every owner and mode bit stays as upstream set it. OpenShift runs Quay as an arbitrary user in group 0, which relies on the group-write bits on `conf/`.
5. Smoke-tests the image as such a user. It renders Quay's nginx configuration with the image's own generator, as the image does at boot, runs `nginx -t`, and checks that the blob location gets `client_body_buffer_size` exactly when `config.yaml` sets it.
6. With `PUSH=true`, publishes the image as `quay.io/ziax/quay:<BASE_VERSION>-<first 12 hex of the commit>`, a single OCI manifest pushed with skopeo, and prints its digest. A tag is published once and never pushed over: the Subscription pins the digest, and quay.io garbage-collects a digest that no tag names. If the tag already holds this commit over this base, it reports its digest and succeeds.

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

**Why not CI.** Neither CI system Ziax runs fits this repository. `build.sh` starts containers (step 3 runs the base
image, step 5 the built one), which the Tekton build pods on vin1-game1 can't: they build images with buildah, but
have no container runtime. And Pipelines-as-Code takes every pipeline definition from the default branch, `master`,
upstream's, whose `.tekton/` holds upstream's Konflux pipelines, while the image is built from `ziax/<version>`. A Quay
bump comes every few months, and the build takes a few minutes by hand.

## Changing it

- **Another change.** Commit it to a branch named `ziax/3.18.4-<topic>`, publish it by hand (*Building and publishing by hand*) if it is to be tried on a cluster, then merge it into `ziax/3.18.4`. Put the digest `build.sh` prints for the merged commit into `RELATED_IMAGE_COMPONENT_QUAY` in cluster-configuration.
- **Upgrading Quay.** The operator migrates the database only when its own version changes, and it migrates with whatever image the override names. With the override still in place, an operator upgrade would run the old release's migrations, record the new version, and never run the new ones. So, in this order:
  1. In cluster-configuration, remove `RELATED_IMAGE_COMPONENT_QUAY` from the Subscription, so the operator goes back to upstream's image of its own version.
  2. Approve the operator's upgrade, which runs the new release's migrations with upstream's image.
  3. Find the commit the new upstream image was built from: `ziax/find-base-commit.sh quay.io/projectquay/quay@sha256:<new digest> upstream/redhat-<x.y> v<new version>`, after fetching upstream's branch and tags. Branch `ziax/<new version>` from it, carry this branch's commits over, and set the `BASE_` values. Publish its image by hand (*Building and publishing by hand*), then put its digest back in the Subscription.

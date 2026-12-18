# Moving a Quay 3.18 registry from Ceph to private B2

This proposal keeps the registry address, database, logical storage location `rgw`
and object prefix `datastorage/registry/`. Quay authorises pulls and redirects clients
to the [download Worker](blob-worker/README.md) on `cr-blobs.ziax.ltd`. Uploads still
go through Quay. No R2 staging, geo-replication or new database schema is required.

## Separate the changes

1. Match the application image to the operator. This branch targets 3.18.4. If the
   installed operator is older, build and test the storage changes on its exact base
   or upgrade the operator in a separate maintenance window while still on Ceph.
   Follow [the upgrade sequence](README.md#changing-it). Review every operator on
   the InstallPlan. Allow for a full registry interruption during schema upgrades.
2. Ensure a recoverable off-cluster database backup, retain the original registry
   keys, and rehearse a restore against an isolated copy. Keep the Ceph bucket and
   claim protected. Resolve any discrepancy between operator readiness and the
   live pods before relying on a config rollout.
3. Exercise the new image on Ceph first. Rehearse the whole switch on a disposable
   registry with separate B2 credentials, signing keys and Worker hostname. Verify
   real multipart writes and copies, robot pulls and pushes, garbage collection,
   deduplication, large layers, resumes, private repository isolation, expired URLs
   and the direct B2 fallback. Check that every puller can reach the download host.
   Include CI cache writes and large BuildConfig pushes in testing. The download
   Worker does not remove Cloudflare's upload request limit.

## Copy online

Use a dedicated source reader and a separate destination writer. Copy the complete
prefix while the registry runs. Keep original paths including legacy objects. Record
source object identity, size and hash, then verify the destination bytes against
each content digest or the source hash. Multipart ETags alone cannot establish this.
Repeat incremental passes and track changed and removed keys. Reconcile a fresh
inventory with database placements. Never run a destructive sync against the source.

## Measure the read-only period

Time two rehearsals. Record how long it takes to drain publishers, roll into read-only
mode, reconcile the final inventory, copy and verify the remaining bytes, switch the
pods, check pulls and resume writes. Use the slower complete rehearsal to set a window
with time for rollback. The initial full copy runs outside this window. At 50 MB/s a
1 GB delta takes about 20 seconds to transfer. Listing, verification and rollout time
are additional and can dominate. Measure these before committing to a duration.

1. Pause publishers, cache writers and other mutations. Drain in-flight uploads.
   Before the freeze, prepare a valid instance service key and its ID for read-only
   startup. [Quay 3.18 checks both at boot](../boot.py#L75). Keep these separate
   from the Worker's URL signing key. Rehearse the Operator's
   [read-only procedure](https://docs.redhat.com/en/documentation/red_hat_quay/3.18/html/red_hat_quay_operator_features/backing-up-and-restoring-intro)
   with the config bundle owner and GitOps reconciliation accounted for.
2. Set `REGISTRY_STATE: readonly`. Wait for **all** old writable pods to exit,
   confirm a push is rejected, verify existing pulls and check the source has stopped
   changing, including pruning, GC and proxy-cache fills. Cold proxy misses may fail.
   If a consistent freeze cannot be demonstrated, stop and reschedule for an outage.
3. Take a coordinated database checkpoint. Re-list both sides and verify the final
   delta and deleted keys. Stop on any unresolved placement, changed source object
   or checksum mismatch. Retain the old store and its credentials.
4. Still read-only, change only the storage configuration and secrets. Keep the
   logical location, prefix and `FEATURE_PROXY_STORAGE: false`. Wait for every pod
   to use B2. Test historical digests and large cold and warm pulls from each region.
   Verify the signed 302 destination, byte ranges and final digests. Keep the old
   endpoint available for outstanding signed URLs.
5. Restore normal mode with publishers still paused. Verify a controlled push and
   pull by digest. Release publishers in stages and monitor errors and storage traffic.

## Rollback

Before any destination writes by Quay, switch the read-only pods back to Ceph,
verify pulls, then reopen. Once normal mode resumes, assume B2 can have new writes
even before CI restarts. For a Worker failure, use the stock B2-compatible
`RadosGWStorage` settings tested during rehearsal and keep B2 authoritative.
For a storage rollback, freeze writes again, reconcile the reverse delta including
deletions against the current database and verify it before switching back. If the
latest acknowledged writes cannot be recovered, keep writes closed. Retire the
original bucket only after recovery, retention and billing have been reviewed.

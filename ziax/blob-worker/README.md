# Private Quay downloads from Backblaze B2

Quay checks repository access, signs the Worker hostname, digest, stored size and expiry,
and redirects the client. Only the Worker holds the B2 reader credential. Quay holds a
separate credential for writes, reads, listing, multipart operations and garbage collection.
Use a private bucket dedicated to this registry. Keep anonymous access disabled.

## Configuration

This is a proposed template for the matching Ziax build. For a test registry, replace
the production hostname in both this example and the Worker configuration. Render each
placeholder as a quoted string via External Secrets. Keep the logical location ID and
prefix unchanged when moving an existing registry. The signed URL expires in at most
600 seconds. The stock config-tool accepts the CloudFlareStorage envelope. This build
selects the Backblaze implementation when the b2_region field is present.

```yaml
DISTRIBUTED_STORAGE_CONFIG:
  rgw:
    - CloudFlareStorage
    - b2_region: "<bucket region>"
      s3_bucket: "<private bucket>"
      storage_path: /datastorage/registry
      s3_access_key: "<registry application key ID>"
      s3_secret_key: "<registry application key>"
      cloudflare_domain: cr-blobs.ziax.ltd
      cloudflare_signing_key: "<PEM RSA private key>"
DISTRIBUTED_STORAGE_PREFERENCE: [rgw]
DISTRIBUTED_STORAGE_DEFAULT_LOCATIONS: [rgw]
FEATURE_PROXY_STORAGE: false
FEATURE_ANONYMOUS_ACCESS: false
```

Use a dedicated RSA key of at least 2048 bits. Supply these Worker bindings through the
deployment secret manager. Keep production and test keys, buckets and hostnames separate.

| Binding | Value |
|---|---|
| `QUAY_PUBLIC_KEY` | Base64 of the corresponding DER SubjectPublicKeyInfo, on one line |
| `B2_REGION` | Same region as Quay, e.g. `eu-central-003` |
| `B2_BUCKET` | Same bucket as Quay |
| `B2_KEY_ID`, `B2_APPLICATION_KEY` | Separate application key, readFiles only, scoped to the bucket and `datastorage/registry/` prefix |
| `LOG_METRICS` | Optional `true` to emit byte counts during a controlled rehearsal |

Quay keeps image names and logins under `cr.ziax.ltd`. After authorising a blob GET,
Quay returns a 302 with the signed URL on `cr-blobs.ziax.ltd`. The client follows it
automatically. Allow HTTPS to both hosts. Moving the Worker to a path on the registry
host would still require that second GET, though it could reuse the registry connection.
Check the zone's Argo settings and billing before cutover. Keep the Workers
Paid subscription. Do not enable automatic full-response caching ahead of the Worker.
Keep invocation and access logs free of signed query strings. For rotation, stage a new
hostname and verifier before changing the Quay key, then keep the old verifier serving
until the last previous URL expires. Never put the private signing key on the Worker.

## Cache behaviour

Only GET and HEAD are accepted. The Worker verifies each URL before looking in its named
cache. Requests to the internal part key have no valid signature. B2 origin requests use
SigV4 with fresh headers. Client logins, cookies and query parameters stay out of B2.
The Worker checks the HTTP status, byte count and range bounds. The OCI client verifies
the digest. Clients receive private, no-store responses.

The Worker splits layers into 64 MiB parts and caches each complete part for up to one year.
Different users, repositories, token expiries and overlapping ranges reuse the same parts
at a given Cloudflare location. Parts can be evicted early. An initial range request may
read a full part. A full cold 20 GiB pull needs 320 parts and up to 960 calls, within the
[paid Cache API limits](https://developers.cloudflare.com/workers/platform/limits/).
Larger layers and legacy paths fall back to Quay streaming. Single byte ranges, suffixes
and resumes are supported. Multiple ranges return 416. The first part's result is exposed
in `X-Quay-First-Part`. Use byte counters for the full transfer. The
[Cache API](https://developers.cloudflare.com/workers/runtime-apis/cache/) is local to
each data centre. It provides no global pinning or tiered cache.

## Verification

Use Node 24, run `npm ci`, `npm test` and `npm run check` in this directory.
The tests run workerd via Miniflare against a simulated B2 origin. They stream a complete
layer larger than 512 MiB twice, compare the SHA-256 hash and count origin requests.
The dry run only bundles the Worker. Run the Python tests in
`storage/test/test_backblaze.py` with the Quay test dependencies as well.

Before enabling the driver, verify real B2 multipart upload, server-side copy, deletion,
lifecycle rules, secret rendering, signed redirects, hot and cold range pulls, retries,
token expiry, cache isolation and metered usage. Measure aggregate B2 GET bytes and
Worker CPU per request. To bypass an unhealthy Worker, switch to standard RadosGWStorage
with the same B2 location, bucket, prefix, endpoint, region_name and SigV4. This sends
temporary signed downloads directly to B2 and can incur non-partner egress charges.

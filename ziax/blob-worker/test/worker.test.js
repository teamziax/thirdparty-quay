import assert from "node:assert/strict";
import { createHash, generateKeyPairSync, sign } from "node:crypto";
import { after, test } from "node:test";
import { build } from "esbuild";
import { Miniflare, Response } from "miniflare";

const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const partSize = 64 * 1024 * 1024;
const small = Buffer.from("registry layer");
const digest = createHash("sha256").update(small).digest("hex");
// Synthetic layer near the largest single production upload seen in the sample.
const bigSize = 923_559_305;
const bigDigest = largeLayerDigest();
const host = "https://blobs.example.org";
const calls = [];
let fault;

function url(hash = digest, size = small.length, ttl = 300) {
  const expires = Math.floor(Date.now() / 1000) + ttl;
  const payload = host + "/v1/sha256/" + hash + "?size=" + size + "&expires=" + expires;
  const signature = sign("sha256", Buffer.from(payload), privateKey);
  return payload + "&signature=" + signature.toString("base64url");
}

async function origin(request) {
  const range = request.headers.get("range");
  calls.push({ range, headers: request.headers, url: request.url });
  if (fault === "unavailable") {
    return new Response("private origin error", { status: 503 });
  }
  if (fault === "redirect") {
    return Response.redirect("https://another.example.org/");
  }
  if (fault === "malformed") {
    return new Response("x", { status: 206, headers: { "Content-Range": "bytes 0-0/1" } });
  }
  if (!range) {
    return new Response(small, { headers: { "Content-Length": String(small.length) } });
  }
  const [, start, end] = /^bytes=(\d+)-(\d+)$/.exec(range);
  const bytes = Buffer.alloc(Number(end) - Number(start) + 1, Number(start) / partSize + 1);
  return new Response(bytes, {
    status: 206,
    headers: { "Content-Length": String(bytes.length), "Content-Range": "bytes " + start + "-" + end + "/" + bigSize },
  });
}

const bundle = await build({ entryPoints: ["worker.js"], bundle: true, format: "esm", write: false });
const mf = new Miniflare({
  cf: false,
  telemetry: { enabled: false },
  workers: [{
    config: {
      name: "quay-blobs-test",
      compatibilityDate: "2026-06-01",
      manifest: {
        mainModule: "worker.js",
        modulesRoot: process.cwd(),
        modules: {
          "worker.js": { type: "esm", contents: bundle.outputFiles[0].text },
        },
      },
      env: {
        B2_BUCKET: { type: "text", value: "quay-test" },
        B2_REGION: { type: "text", value: "eu-central-003" },
        B2_KEY_ID: { type: "text", value: "read-only-id" },
        B2_APPLICATION_KEY: { type: "text", value: "local-fixture" },
        QUAY_PUBLIC_KEY: {
          type: "text",
          value: publicKey.export({ type: "spki", format: "der" }).toString("base64"),
        },
      },
    },
    dev: {
      cacheAPI: true,
      outboundService: { type: "fetcher", handler: origin },
    },
  }],
});
after(async () => {
  await mf.dispose();
});

async function read(target, init) {
  const response = await mf.dispatchFetch(target, init);
  const body = Buffer.from(await response.arrayBuffer());
  return { body, status: response.status, headers: response.headers };
}

test("only a signed immutable download can read B2, and fresh tokens share cached bytes", async () => {
  const result = await read(url(), { headers: { Authorization: "Bearer client", Cookie: "private" } });
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("x-quay-first-part"), "MISS");
  assert.equal(result.headers.get("content-length"), String(small.length));
  assert.match(result.headers.get("cache-control"), /no-store/);
  assert.deepEqual(result.body, small);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].headers.get("cookie"), null);
  assert.match(calls[0].headers.get("authorization"), /^AWS4-HMAC-SHA256 Credential=read-only-id\//);
  assert.equal(calls[0].url, "https://s3.eu-central-003.backblazeb2.com/quay-test/datastorage/registry/sha256/" + digest.slice(0, 2) + "/" + digest);
  const second = await read(url(digest, small.length, 120));
  assert.equal(second.headers.get("x-quay-first-part"), "HIT");
  assert.deepEqual(second.body, small);
  assert.equal(calls.length, 1);
});

test("expired, altered and unsigned requests fail even after warming the cache", async () => {
  const count = calls.length;
  const valid = url();
  const invalid = [
    valid.split("?")[0],
    valid.replace(digest, bigDigest),
    valid.replace("size=14", "size=15"),
    valid.replace("blobs.", "other."),
    valid + "&size=14",
    url(digest, small.length, -5),
    url(digest, small.length, 3600),
    host + "/_parts/v1/quay-test/anything",
  ];
  for (const target of invalid) {
    assert.equal((await read(target)).status, 403);
  }
  assert.equal((await read(valid, { method: "PUT" })).status, 405);
  assert.equal(calls.length, count);
});

test("support HEAD, zero-length, ranges, suffix, unsatisfiable ranges and If-Range", async () => {
  const head = await read(url(), { method: "HEAD" });
  assert.equal(head.headers.get("content-length"), String(small.length));
  assert.equal(head.body.length, 0);
  const empty = await read(url("0".repeat(64), 0));
  assert.equal(empty.status, 200);
  assert.equal(empty.body.length, 0);
  for (const [range, expected] of [["0-7", "registry"], ["-5", "layer"], ["9-", "layer"], ["9-99", "layer"]]) {
    const result = await read(url(), { headers: { Range: "bytes=" + range } });
    assert.equal(result.status, 206);
    assert.equal(result.body.toString(), expected);
  }
  for (const range of ["bytes=14-", "bytes=4-1", "bytes=-0", "bytes=0-1,4-5"]) {
    const result = await read(url(), { headers: { Range: range } });
    assert.equal(result.status, 416);
    assert.equal(result.headers.get("content-range"), "bytes */14");
  }
  const changed = await read(url(), { headers: { Range: "bytes=2-", "If-Range": '"old"' } });
  assert.equal(changed.status, 200);
  assert.deepEqual(changed.body, small);
});

test("do not cache B2 failures, redirects or invalid partial responses", async () => {
  const count = calls.length;
  const target = url("f".repeat(64), small.length);
  for (const error of ["unavailable", "redirect", "malformed"]) {
    fault = error;
    const result = await read(target);
    assert.equal(result.status, 502);
    assert.equal(result.body.length, 0);
  }
  fault = null;
  assert.equal(calls.length, count + 3);
  assert.equal((await read(target)).status, 200);
});

async function waitForPart(start) {
  // For a short range the client can finish before the Worker fills the rest
  // of the final part. Assert persistence before measuring a warm response.
  const storage = await mf.getCaches();
  const cache = await storage.open("quay-blobs-v1");
  const end = Math.min(start + partSize, bigSize) - 1;
  const key = host + "/_parts/v1/quay-test/datastorage/registry/sha256/" +
    bigDigest.slice(0, 2) + "/" + bigDigest + "/" + start + "-" + end;
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const found = await cache.match(key);
    if (found) {
      await found.body.cancel();
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.fail("Timed out waiting for a complete cached part");
}

test("a resumed pull straddling 512 MiB reuses both parts once cached", async () => {
  const count = calls.length;
  const start = 8 * partSize - 2;
  const range = "bytes=" + start + "-" + (start + 5);
  for (const ttl of [100, 200]) {
    const result = await read(url(bigDigest, bigSize, ttl), { headers: { Range: range } });
    assert.equal(result.status, 206);
    assert.equal(result.headers.get("content-range"), "bytes " + start + "-" + (start + 5) + "/" + bigSize);
    assert.deepEqual(result.body, Buffer.from([8, 8, 9, 9, 9, 9]));
    assert.equal(calls.length, count + 2);
    if (ttl === 100) {
      await waitForPart(8 * partSize);
    }
  }
  assert.equal(calls.at(-2).range, "bytes=" + (7 * partSize) + "-" + (8 * partSize - 1));
  assert.equal(calls.at(-1).range, "bytes=" + (8 * partSize) + "-" + (9 * partSize - 1));
});

function largeLayerDigest() {
  const hash = createHash("sha256");
  for (let start = 0; start < bigSize; start += partSize) {
    const block = Buffer.alloc(65536, start / partSize + 1);
    const length = Math.min(partSize, bigSize - start);
    for (let pos = 0; pos < length; pos += block.length) {
      hash.update(block.subarray(0, Math.min(length - pos, block.length)));
    }
  }
  return hash.digest("hex");
}

test("a complete layer over 512 MiB streams with the correct digest and stays warm", async () => {
  for (const ttl of [250, 320]) {
    const count = calls.length;
    const response = await mf.dispatchFetch(url(bigDigest, bigSize, ttl));
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("content-length"), String(bigSize));
    const hash = createHash("sha256");
    for await (const chunk of response.body) {
      hash.update(chunk);
    }
    assert.equal(hash.digest("hex"), bigDigest);
    if (ttl === 250) {
      await waitForPart(Math.floor((bigSize - 1) / partSize) * partSize);
    } else {
      assert.equal(calls.length, count);
    }
  }
});

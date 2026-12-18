import { AwsClient } from "aws4fetch";

// A cold 20 GiB layer uses 320 * (match + fetch + put) = 960 operations.
// Keep the size in the key so a future change cannot mix incompatible parts.
const PART_SIZE = 64 * 1024 * 1024;
const MAX_SIZE = 20 * 1024 * 1024 * 1024;
const PRIVATE = { "Cache-Control": "private, no-store, no-transform" };

function decode(value) {
  const raw = atob(value.replaceAll("-", "+").replaceAll("_", "/"));
  return Uint8Array.from(raw, (character) => character.charCodeAt(0));
}

async function authorize(url, env) {
  const path = /^\/v1\/(sha256\/[0-9a-f]{64}|sha512\/[0-9a-f]{128})$/.exec(url.pathname);
  const query = /^\?size=(0|[1-9]\d{0,10})&expires=(\d{10})&signature=([\w-]{342,1024})$/.exec(url.search);
  if (!path || !query || url.protocol !== "https:") {
    return null;
  }
  const size = Number(query[1]);
  const expires = Number(query[2]);
  const now = Math.floor(Date.now() / 1000);
  if (size > MAX_SIZE || expires <= now || expires > now + 630) {
    return null;
  }

  const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
  const key = await crypto.subtle.importKey("spki", decode(env.QUAY_PUBLIC_KEY), algorithm, false, ["verify"]);
  const message = url.origin + url.pathname + "?size=" + size + "&expires=" + expires;
  const valid = await crypto.subtle.verify(
    algorithm, key, decode(query[3]), new TextEncoder().encode(message),
  );
  if (!valid) {
    return null;
  }
  const [hash, digest] = path[1].split("/");
  return { hash, digest, size, origin: url.origin };
}

function requestedRange(header, size) {
  if (header === null) {
    return { start: 0, end: size - 1 };
  }
  const match = /^bytes=(\d*)-(\d*)$/i.exec(header);
  if (!match || !size || (!match[1] && !match[2])) {
    return null;
  }
  const start = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
  const end = match[1] && match[2] ? Math.min(Number(match[2]), size - 1) : size - 1;
  if (start > end || !Number.isSafeInteger(start) || !Number.isSafeInteger(end)) {
    return null;
  }
  return { start, end };
}

async function readPart(env, blob, cache, client, start) {
  const end = Math.min(start + PART_SIZE, blob.size) - 1;
  const length = end - start + 1;
  const path = "/datastorage/registry/" + blob.hash + "/" + blob.digest.slice(0, 2) + "/" + blob.digest;
  const key = new Request(blob.origin + "/_parts/v1/" + env.B2_BUCKET + path + "/" + start + "-" + end);
  const cached = await cache.match(key).catch(() => undefined);
  if (cached) {
    return { response: cached, start, end, length, hit: true };
  }

  // Construct our own origin request. Never forward the client's headers, cookies,
  // authentication or signature. Cache only complete, validated aligned parts.
  const partial = blob.size > PART_SIZE;
  const headers = { "Accept-Encoding": "identity" };
  if (partial) {
    headers.Range = "bytes=" + start + "-" + end;
  }
  const target = "https://s3." + env.B2_REGION + ".backblazeb2.com/" + env.B2_BUCKET + path;
  const signed = await client.sign(target, { headers });
  const response = await fetch(signed, { redirect: "manual", cache: "no-store" });
  const expectedRange = "bytes " + start + "-" + end + "/" + blob.size;
  if (response.status !== (partial ? 206 : 200)
      || response.headers.get("Content-Length") !== String(length)
      || (partial && response.headers.get("Content-Range") !== expectedRange)
      || !response.body) {
    await response.body?.cancel();
    throw new Error("B2 returned an unexpected response");
  }
  return { response, start, end, length, key, hit: false };
}

function fillCache(cache, part, ctx) {
  // Cache API rejects 206. Each complete aligned part is its own 200 object.
  // Backpressure on both consumers keeps memory bounded even on very slow pulls.
  const stream = new FixedLengthStream(part.length);
  const writer = stream.writable.getWriter();
  const response = new Response(stream.readable, {
    headers: {
      "Content-Type": "application/octet-stream",
      "Cache-Control": "public, max-age=31536000, immutable, no-transform",
    },
  });
  ctx.waitUntil(cache.put(part.key, response).catch(async () => {
    await stream.readable.cancel().catch(() => {});
    console.warn("Blob cache write failed");
  }));
  return writer;
}

async function deliverPart(part, range, output, cache, ctx) {
  let writer = part.hit ? null : fillCache(cache, part, ctx);
  let offset = part.start;
  try {
    for await (const bytes of part.response.body) {
      if (offset + bytes.length > part.end + 1) {
        throw new Error("Oversized layer part");
      }
      if (writer) {
        try {
          await writer.write(bytes);
        } catch {
          writer = null;
        }
      }
      const from = Math.max(range.start - offset, 0);
      const to = Math.min(range.end + 1 - offset, bytes.length);
      if (to > from) {
        await output.write(bytes.subarray(from, to));
      }
      offset += bytes.length;
    }
    if (offset !== part.end + 1) {
      throw new Error("Truncated layer part");
    }
    await writer?.close().catch(() => {});
  } catch (error) {
    await writer?.abort(error).catch(() => {});
    throw error;
  }
}

async function download(env, blob, range, headers, status, ctx) {
  const cache = await caches.open("quay-blobs-v1");
  const client = new AwsClient({
    service: "s3",
    region: env.B2_REGION,
    accessKeyId: env.B2_KEY_ID,
    secretAccessKey: env.B2_APPLICATION_KEY,
  });
  const start = Math.floor(range.start / PART_SIZE) * PART_SIZE;
  let part = await readPart(env, blob, cache, client, start);
  headers["X-Quay-First-Part"] = part.hit ? "HIT" : "MISS";
  const stream = new FixedLengthStream(range.end - range.start + 1);
  const output = stream.writable.getWriter();
  async function pump() {
    let cachedBytes = 0;
    let originBytes = 0;
    try {
      while (true) {
        await deliverPart(part, range, output, cache, ctx);
        if (part.hit) {
          cachedBytes += part.length;
        } else {
          originBytes += part.length;
        }
        if (part.end >= range.end) {
          break;
        }
        part = await readPart(env, blob, cache, client, part.end + 1);
      }
      await output.close();
      if (env.LOG_METRICS === "true") {
        console.log({ cachedBytes, originBytes, requestedBytes: range.end - range.start + 1 });
      }
    } catch (error) {
      await output.abort(error).catch(() => {});
      console.warn("Layer stream interrupted");
    }
  }
  ctx.waitUntil(pump());
  return new Response(stream.readable, { status, headers });
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response(null, { status: 405, headers: { ...PRIVATE, Allow: "GET, HEAD" } });
    }
    const blob = await authorize(new URL(request.url), env).catch(() => null);
    if (!blob) {
      return new Response(null, { status: 403, headers: PRIVATE });
    }
    const etag = '"' + blob.digest + '"';
    const ifRange = request.headers.get("If-Range");
    const partial = request.method === "GET" && (!ifRange || ifRange === etag);
    const header = partial ? request.headers.get("Range") : null;
    const range = requestedRange(header, blob.size);
    if (!range) {
      return new Response(null, {
        status: 416, headers: { ...PRIVATE, "Content-Range": "bytes */" + blob.size },
      });
    }
    const headers = {
      ...PRIVATE,
      "Accept-Ranges": "bytes",
      "Content-Type": "application/octet-stream",
      "Docker-Content-Digest": blob.hash + ":" + blob.digest,
      ETag: etag,
    };
    if (request.method === "HEAD" || blob.size === 0) {
      headers["Content-Length"] = String(blob.size);
      return new Response(null, { headers });
    }
    if (header !== null) {
      headers["Content-Range"] = "bytes " + range.start + "-" + range.end + "/" + blob.size;
    }
    try {
      return await download(env, blob, range, headers, header === null ? 200 : 206, ctx);
    } catch {
      return new Response(null, { status: 502, headers: PRIVATE });
    }
  },
};

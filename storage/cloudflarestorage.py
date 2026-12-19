import base64
import logging
import re
import time
import urllib.parse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from io import BytesIO

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding

from storage.cloud import (
    RadosGWStorage,
    S3Storage,
    is_in_network_request,
    multipart_uploads_completed,
    multipart_uploads_started,
)
from util.registry.filelike import READ_UNTIL_END

logger = logging.getLogger(__name__)


class CloudFlareS3Storage(S3Storage):
    """
    CloudFlare CDN backed by S3 storage
    """

    def __init__(
        self,
        context,
        cloudflare_domain,
        cloudflare_privatekey_filename,
        storage_path,
        s3_bucket,
        s3_region,
        *args,
        **kwargs,
    ):
        super(CloudFlareS3Storage, self).__init__(
            context, storage_path, s3_bucket, s3_region=s3_region, *args, **kwargs
        )

        self.context = context
        self.cloudflare_domain = cloudflare_domain
        self.cloudflare_privatekey = self._load_private_key(cloudflare_privatekey_filename)
        self.region = s3_region

    def get_direct_download_url(
        self, path, request_ip=None, expires_in=60, requires_cors=False, head=False, **kwargs
    ):
        # If CloudFlare could not be loaded, fall back to normal S3.
        s3_presigned_url = super(CloudFlareS3Storage, self).get_direct_download_url(
            path, request_ip, expires_in, requires_cors, head
        )
        logger.debug(f"s3 presigned_url: {s3_presigned_url}")
        if self.cloudflare_privatekey is None or request_ip is None:
            return s3_presigned_url

        if is_in_network_request(self._context, request_ip, self.region):
            if kwargs.get("cdn_specific", False):
                logger.debug(
                    "Request came from within network but namespace is protected: %s", path
                )
            else:
                logger.debug("Request is from within the network, returning S3 URL")
                return s3_presigned_url

        s3_url_parsed = urllib.parse.urlparse(s3_presigned_url)

        cf_url_parsed = s3_url_parsed._replace(netloc=self.cloudflare_domain)

        expire_date = datetime.now() + timedelta(seconds=expires_in)
        signed_url = self._cf_sign_url(cf_url_parsed, date_less_than=expire_date, **kwargs)
        logger.debug(
            'Returning CloudFlare URL for path "%s" with IP "%s": %s',
            path,
            request_ip,
            signed_url,
        )
        return signed_url

    def _cf_sign_url(self, cf_url_parsed, date_less_than, **kwargs):
        expiry_ts = date_less_than.timestamp()
        sign_data = "%s@%d" % (cf_url_parsed.path, expiry_ts)
        signature = self.cloudflare_privatekey.sign(
            sign_data.encode("utf8"), padding.PKCS1v15(), hashes.SHA256()
        )
        signature_b64 = base64.b64encode(signature)

        return self._build_signed_url(cf_url_parsed, signature_b64, date_less_than, **kwargs)

    def _build_signed_url(self, cf_url_parsed, signature, expiry_date, **kwargs):
        query = cf_url_parsed.query
        url_dict = dict(urllib.parse.parse_qsl(query))
        params = {
            "cf_sign": signature,
            "cf_expiry": "%d" % expiry_date.timestamp(),
            "region": self.region,
        }
        # Additional params for usage calculation. They are removed
        # from the URL before sending to S3 by the CloudFlare worker
        if kwargs.get("namespace"):
            params["namespace"] = kwargs.get("namespace")
        if kwargs.get("username"):
            params["username"] = kwargs.get("username")
        if kwargs.get("repo_name"):
            params["repo_name"] = kwargs.get("repo_name")

        url_dict.update(params)
        url_new_query = urllib.parse.urlencode(url_dict)
        url_parse = cf_url_parsed._replace(query=url_new_query)
        return urllib.parse.urlunparse(url_parse)

    @lru_cache(maxsize=1)
    def _load_private_key(self, cloudfront_privatekey_filename):
        """
        Returns the private key, loaded from the config provider, used to sign direct download URLs
        to CloudFront.
        """
        if self._context.config_provider is None:
            return None

        with self._context.config_provider.get_volume_file(
            cloudfront_privatekey_filename,
            mode="rb",
        ) as key_file:
            return serialization.load_pem_private_key(
                key_file.read(), password=None, backend=default_backend()
            )


class R2CloudFlareStorage(RadosGWStorage):
    """Use the private R2 S3 endpoint for storage and a Worker for OCI pulls."""

    # Duplicate uploads use the same uploads/<uuid> keys as server-side copies.
    # Let the existing aged-upload sweep reclaim both, outside the client's PUT.
    defer_duplicate_cleanup = True

    # Keep at most two 8 MiB part bodies in flight per incoming request.
    _part_size = 8 * 1024 * 1024
    _parallel_parts = 2

    def __init__(
        self,
        context,
        storage_path,
        s3_bucket,
        s3_access_key,
        s3_secret_key,
        r2_account_id,
        cloudflare_domain,
        cloudflare_privatekey_filename,
    ):
        if not re.fullmatch(r"[a-f0-9]{32}", r2_account_id):
            raise ValueError("Invalid R2 account ID")
        if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", cloudflare_domain):
            raise ValueError("Expected a lowercase Worker hostname")
        if storage_path.strip("/") != "datastorage/registry":
            raise ValueError("Expected the registry prefix used by the blob Worker")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.pem", cloudflare_privatekey_filename):
            raise ValueError("Expected a PEM filename in the Quay config bundle")
        if context.config_provider is None:
            raise ValueError("Missing Quay config provider for the R2 signing key")

        self.edge = "https://" + cloudflare_domain
        with context.config_provider.get_volume_file(
            cloudflare_privatekey_filename, mode="rb"
        ) as key:
            self.signer = serialization.load_pem_private_key(key.read(), password=None)
        if not isinstance(self.signer, ed25519.Ed25519PrivateKey):
            raise ValueError("Expected an Ed25519 signing key")

        super().__init__(
            context,
            hostname=f"{r2_account_id}.r2.cloudflarestorage.com",
            is_secure=True,
            storage_path=storage_path,
            access_key=s3_access_key,
            secret_key=s3_secret_key,
            bucket_name=s3_bucket,
            region_name="auto",
            signature_version="s3v4",
        )
        # Avoid optional AWS checksum trailers on S3-compatible requests.
        config = Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            s3={"addressing_style": "path"},
        )
        self._connect_kwargs["config"] = self._connect_kwargs["config"].merge(config)

    def _read_part(self, in_fp, remaining):
        size = self._part_size
        if remaining != READ_UNTIL_END:
            size = min(size, remaining)
        with BytesIO() as buffer:
            n = self.stream_write_to_fp(in_fp, buffer, size)
            if remaining != READ_UNTIL_END and n != size:
                raise IOError("R2 upload ended before the declared range")
            return buffer.getvalue()

    def _write_upload_chunk(self, path, in_fp, length, content_type):
        # A final PUT often omits Content-Range and has no body. Probe the actual
        # stream before opening an upload. Only the request thread advances the
        # digest, decompression and quota handlers, even during multipart I/O.
        client = self.get_cloud_conn()
        target = {"Bucket": self._bucket_name, "Key": self._init_path(path)}
        options = {"ContentType": content_type} if content_type else {}
        upload = None
        try:
            body = self._read_part(in_fp, length)
            if not body:
                return 0, None
            if len(body) < self._part_size or len(body) == length:
                client.put_object(**target, **options, Body=body)
                return len(body), None

            created = client.create_multipart_upload(**target, **options)
            upload = dict(target, UploadId=created["UploadId"])
            multipart_uploads_started.inc()
            parts = []
            pending = deque()
            written = 0
            with ThreadPoolExecutor(max_workers=self._parallel_parts) as pool:
                while body:
                    number = len(parts) + len(pending) + 1
                    future = pool.submit(client.upload_part, **upload, PartNumber=number, Body=body)
                    pending.append(future)
                    written += len(body)
                    del body
                    if len(pending) == self._parallel_parts:
                        self._collect_part(pending, parts)
                    remaining = READ_UNTIL_END if length == READ_UNTIL_END else length - written
                    body = self._read_part(in_fp, remaining)
                while pending:
                    self._collect_part(pending, parts)

            self._perform_action_with_retry(
                client.complete_multipart_upload, **upload, MultipartUpload={"Parts": parts}
            )
            upload = None
            multipart_uploads_completed.inc()
            return written, None
        except (BotoCoreError, ClientError, IOError) as error:
            return 0, error
        finally:
            # Join in-flight writes before aborting. An incomplete staging key
            # must never be recorded as a resumable chunk.
            if upload is not None:
                try:
                    client.abort_multipart_upload(**upload)
                except (BotoCoreError, ClientError, IOError):
                    logger.exception("Failed to abort R2 staging upload")

    @staticmethod
    def _collect_part(pending, parts):
        # CompleteMultipartUpload requires ETags in part order.
        response = pending.popleft().result()
        parts.append({"PartNumber": len(parts) + 1, "ETag": response["ETag"]})

    def complete_chunked_upload(self, uuid, final_path, storage_metadata):
        chunks = self._chunk_list_from_metadata(storage_metadata)
        if len(chunks) > 1:
            # Quay splits large PATCH chunks before UploadPartCopy. R2 requires
            # uniform non-final parts and a final part no larger than the rest.
            lengths = [
                part.length
                for chunk in chunks
                for part in self._rechunk(chunk, self.maximum_chunk_size)
            ]
            if (
                len(lengths) > 10000
                or any(length != lengths[0] for length in lengths[:-1])
                or lengths[-1] > lengths[0]
            ):
                self._initialize_cloud_conn()
                self._client_side_chunk_join(final_path, chunks)
                return
        super().complete_chunked_upload(uuid, final_path, storage_metadata)

    def get_direct_download_url(
        self, path, request_ip=None, expires_in=60, requires_cors=False, head=False, **kwargs
    ):
        if "blob_size" not in kwargs:
            # Preserve the storage API for non-registry consumers such as log exports.
            return super().get_direct_download_url(
                path, request_ip, expires_in, requires_cors, head
            )

        size = kwargs["blob_size"]
        if requires_cors or type(size) is not int or not 0 <= size <= 20 * 1024**3:
            return None
        if not re.fullmatch(
            r"(?:sha256/[a-f0-9]{2}/[a-f0-9]{64}|sha512/[a-f0-9]{2}/[a-f0-9]{128})", path
        ):
            return None
        algorithm, prefix, digest = path.split("/")
        if prefix != digest[:2]:
            return None

        # Sign only the immutable path and its length. Never forward S3 credentials,
        # repository names, or usernames to the client or key the cache by token.
        expires = int(time.time()) + min(expires_in, 60)
        url = f"{self.edge}/v1/{algorithm}/{digest}?size={size}&expires={expires}"
        signature = self.signer.sign(url.encode("ascii"))
        encoded = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
        return f"{url}&signature={encoded}"

import base64
import logging
import re
import time
import urllib.parse
from datetime import datetime, timedelta
from functools import lru_cache

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

logger = logging.getLogger(__name__)

from storage.cloud import RadosGWStorage, S3Storage, is_in_network_request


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


class BackblazeCloudFlareStorage(RadosGWStorage):
    """Write directly to private B2. Only redirect authorised, immutable OCI blobs."""

    def __init__(
        self,
        context,
        storage_path,
        s3_bucket,
        s3_access_key,
        s3_secret_key,
        b2_region,
        cloudflare_domain,
        cloudflare_signing_key,
    ):
        if not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]{3}", b2_region):
            raise ValueError("Invalid B2 region")
        if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", cloudflare_domain):
            raise ValueError("Expected a lowercase Worker hostname")
        if storage_path.strip("/") != "datastorage/registry":
            raise ValueError("Expected the registry prefix used by the blob Worker")
        self.edge = "https://" + cloudflare_domain
        self.signer = serialization.load_pem_private_key(
            cloudflare_signing_key.encode("ascii"), password=None
        )
        if not isinstance(self.signer, rsa.RSAPrivateKey) or self.signer.key_size < 2048:
            raise ValueError("Expected an RSA signing key of at least 2048 bits")

        # RadosGWStorage supports an explicit endpoint AND a SigV4 region,
        # including server-side multipart copy. S3Storage infers an AWS host.
        super().__init__(
            context,
            hostname=f"s3.{b2_region}.backblazeb2.com",
            is_secure=True,
            storage_path=storage_path,
            access_key=s3_access_key,
            secret_key=s3_secret_key,
            bucket_name=s3_bucket,
            region_name=b2_region,
            signature_version="s3v4",
        )

    def get_direct_download_url(
        self, path, request_ip=None, expires_in=60, requires_cors=False, head=False, **kwargs
    ):
        if "blob_size" not in kwargs:
            # Preserve the storage API for non-registry consumers such as log exports.
            return super().get_direct_download_url(path, request_ip, expires_in, requires_cors, head)

        size = kwargs["blob_size"]
        if requires_cors or not isinstance(size, int) or not 0 <= size <= 20 * 1024**3:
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
        expires = int(time.time()) + min(expires_in, 600)
        url = f"{self.edge}/v1/{algorithm}/{digest}?size={size}&expires={expires}"
        signature = self.signer.sign(url.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        encoded = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
        return f"{url}&signature={encoded}"

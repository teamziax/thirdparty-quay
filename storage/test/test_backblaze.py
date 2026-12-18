import base64
from io import BytesIO
from unittest.mock import patch
from urllib.parse import urlsplit

import boto3
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from moto import mock_aws

from storage import get_storage_driver
from storage.cloudflarestorage import BackblazeCloudFlareStorage, CloudFlareS3Storage
from storage.distributedstorage import DistributedStorage


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def settings(signing_key):
    return {
        "cloudflare_domain": "blobs.example.org",
        "cloudflare_signing_key": signing_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        "b2_region": "eu-central-003",
        "s3_bucket": "test-bucket",
        "s3_access_key": "test-id",
        "s3_secret_key": "test-key",
        "storage_path": "/datastorage/registry",
    }


def backend(settings):
    return get_storage_driver("rgw", None, None, None, ["CloudFlareStorage", settings])


def test_private_origin(settings):
    driver = backend(settings)
    assert isinstance(driver, BackblazeCloudFlareStorage)
    assert driver._connect_kwargs["endpoint_url"] == "https://s3.eu-central-003.backblazeb2.com"
    assert driver._connect_kwargs["region_name"] == "eu-central-003"
    assert driver._connect_kwargs["config"].signature_version == "s3v4"
    assert driver._init_path("test") == "datastorage/registry/test"
    assert driver.server_side_assembly


@pytest.mark.parametrize("algorithm, length", [("sha256", 64), ("sha512", 128)])
def test_redirect_without_origin_lookup(settings, signing_key, algorithm, length):
    store = DistributedStorage({"rgw": backend(settings)}, ["rgw"])
    digest = "a" * length
    with patch("storage.cloudflarestorage.time.time", return_value=123456):
        url = store.get_direct_download_url(
            ["rgw"],
            f"{algorithm}/aa/{digest}",
            blob_size=42,
            username="robot",
            namespace="internal",
            repo_name="build-cache",
        )
    payload, encoded = url.split("&signature=")
    assert payload == f"https://blobs.example.org/v1/{algorithm}/{digest}?size=42&expires=124056"
    signing_key.public_key().verify(
        base64.urlsafe_b64decode(encoded + "=="),
        payload.encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    assert urlsplit(url).hostname == settings["cloudflare_domain"]


@pytest.mark.parametrize("path", ["uploads/temp", "sharedimages/u/layer", "sha256/ff/" + "a" * 64])
def test_only_content_addressed_blobs_are_redirected(settings, path):
    assert backend(settings).get_direct_download_url(path, blob_size=1) is None


@pytest.mark.parametrize(
    "key,value",
    [
        ("cloudflare_domain", "https://invalid.example"),
        ("b2_region", "us.invalid"),
        ("storage_path", "/wrong-prefix"),
        ("cloudflare_signing_key", "invalid"),
    ],
)
def test_invalid_configuration(settings, key, value):
    settings[key] = value
    with pytest.raises(ValueError):
        backend(settings)


def test_unmodified_cloudflare_driver(settings):
    del settings["b2_region"]
    del settings["cloudflare_signing_key"]
    settings.update(s3_region="us-east-1", cloudflare_privatekey_filename="test.pem")
    assert isinstance(backend(settings), CloudFlareS3Storage)


@pytest.mark.parametrize(
    "parts", [[b"single"], [b"x" * (5 * 1024 * 1024), b"tail"]], ids=["copy", "multipart"]
)
def test_upload_and_delete_with_b2_endpoint(settings, monkeypatch, parts):
    endpoint = "https://s3.eu-central-003.backblazeb2.com"
    monkeypatch.setenv("MOTO_S3_CUSTOM_ENDPOINTS", endpoint)
    monkeypatch.setenv("S3_IGNORE_SUBDOMAIN_BUCKETNAME", "true")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=settings["s3_bucket"])
        driver = backend(settings)
        upload_id, metadata = driver.initiate_chunked_upload()
        for part in parts:
            size, metadata, error = driver.stream_upload_chunk(
                upload_id, 0, len(part), BytesIO(part), metadata
            )
            assert size == len(part)
            assert error is None
        path = "sha256/aa/" + "a" * 64
        driver.complete_chunked_upload(upload_id, path, metadata)
        assert driver.get_content(path) == b"".join(parts)
        driver.remove(path)
        assert not driver.exists(path)

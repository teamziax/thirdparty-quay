import base64
from datetime import timedelta
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import boto3
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from moto import mock_aws

from storage import get_storage_driver
from storage.cloudflarestorage import CloudFlareS3Storage, R2CloudFlareStorage
from storage.distributedstorage import DistributedStorage


@pytest.fixture(scope="module")
def signing_key():
    return ed25519.Ed25519PrivateKey.generate()


@pytest.fixture
def settings():
    return {
        "cloudflare_domain": "blobs.example.org",
        "cloudflare_privatekey_filename": "quay-blobs.pem",
        "r2_account_id": "a" * 32,
        "s3_bucket": "test-bucket",
        "s3_access_key": "test-id",
        "s3_secret_key": "test-key",
        "storage_path": "/datastorage/registry",
    }


def backend(settings, signing_key):
    pem = signing_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    provider = Mock()
    provider.get_volume_file.return_value = BytesIO(pem)
    driver = get_storage_driver("rgw", None, provider, None, ["CloudFlareStorage", settings])
    provider.get_volume_file.assert_called_once_with("quay-blobs.pem", mode="rb")
    return driver


def test_private_origin(settings, signing_key):
    driver = backend(settings, signing_key)
    assert isinstance(driver, R2CloudFlareStorage)
    assert (
        driver._connect_kwargs["endpoint_url"]
        == "https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.r2.cloudflarestorage.com"
    )
    assert driver._connect_kwargs["region_name"] == "auto"
    assert driver._connect_kwargs["config"].signature_version == "s3v4"
    assert driver._init_path("test") == "datastorage/registry/test"
    assert driver.server_side_assembly
    store = DistributedStorage({"rgw": driver, "other": driver}, ["rgw", "other"])
    assert store.can_defer_duplicate_cleanup("rgw")
    assert not store.can_defer_duplicate_cleanup("other")


@pytest.mark.parametrize("algorithm, length", [("sha256", 64), ("sha512", 128)])
def test_redirect_without_origin_lookup(settings, signing_key, algorithm, length):
    store = DistributedStorage({"rgw": backend(settings, signing_key)}, ["rgw"])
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
    assert payload == f"https://blobs.example.org/v1/{algorithm}/{digest}?size=42&expires=123516"
    assert len(encoded) == 86
    signature = base64.urlsafe_b64decode(encoded + "==")
    assert base64.urlsafe_b64encode(signature).decode().rstrip("=") == encoded
    signing_key.public_key().verify(signature, payload.encode("ascii"))
    assert urlsplit(url).hostname == settings["cloudflare_domain"]


def test_r2_rejects_legacy_rsa_key(settings):
    legacy = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(ValueError, match="Ed25519"):
        backend(settings, legacy)


@pytest.mark.parametrize("path", ["uploads/temp", "sharedimages/u/layer", "sha256/ff/" + "a" * 64])
def test_only_content_addressed_blobs_are_redirected(settings, signing_key, path):
    assert backend(settings, signing_key).get_direct_download_url(path, blob_size=1) is None


@pytest.mark.parametrize(
    "key,value",
    [
        ("cloudflare_domain", "https://invalid.example"),
        ("r2_account_id", "us.invalid"),
        ("storage_path", "/wrong-prefix"),
        ("cloudflare_privatekey_filename", "../key.pem"),
    ],
)
def test_invalid_configuration(settings, signing_key, key, value):
    settings[key] = value
    with pytest.raises(ValueError):
        backend(settings, signing_key)


def test_unmodified_cloudflare_driver(settings):
    del settings["r2_account_id"]
    settings.update(s3_region="us-east-1")
    driver = get_storage_driver("rgw", None, None, None, ["CloudFlareStorage", settings])
    assert isinstance(driver, CloudFlareS3Storage)


@pytest.mark.parametrize("size", [-1, None, True, 20 * 1024**3 + 1])
def test_invalid_size_falls_back_to_registry_stream(settings, signing_key, size):
    path = "sha256/aa/" + "a" * 64
    assert backend(settings, signing_key).get_direct_download_url(path, blob_size=size) is None


def test_missing_config_provider_fails_closed(settings):
    with pytest.raises(ValueError, match="config provider"):
        get_storage_driver("rgw", None, None, None, ["CloudFlareStorage", settings])


@pytest.mark.parametrize(
    "sizes,reassemble",
    [
        ([16], False),
        ([5 * 1024**2, 5 * 1024**2, 32], False),
        ([5 * 1024**2, 6 * 1024**2, 32], True),
        ([5 * 1024**2, 6 * 1024**2], True),
        ([32, 16], True),
    ],
    ids=["single", "uniform", "uneven", "larger-final", "small"],
)
def test_chunked_upload_and_delete(settings, signing_key, monkeypatch, sizes, reassemble):
    endpoint = "https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.r2.cloudflarestorage.com"
    monkeypatch.setenv("MOTO_S3_CUSTOM_ENDPOINTS", endpoint)
    monkeypatch.setenv("S3_IGNORE_SUBDOMAIN_BUCKETNAME", "true")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=settings["s3_bucket"])
        driver = backend(settings, signing_key)
        upload_id, metadata = driver.initiate_chunked_upload()
        parts = []
        for index, length in enumerate(sizes):
            part = bytes([index + 1]) * length
            parts.append(part)
            size, metadata, error = driver.stream_upload_chunk(
                upload_id, 0, len(part), BytesIO(part), metadata
            )
            assert size == len(part)
            assert error is None
        path = "sha256/aa/" + "a" * 64
        with patch.object(driver, "stream_write", wraps=driver.stream_write) as stream_write:
            driver.complete_chunked_upload(upload_id, path, metadata)
            assert stream_write.called is reassemble
        if reassemble:
            for chunk in driver._chunk_list_from_metadata(metadata):
                assert not driver.exists(chunk.path)
        assert driver.get_content(path) == b"".join(parts)
        if len(parts) == 1:
            chunk = driver._chunk_list_from_metadata(metadata)[0]
            driver.clean_partial_uploads(timedelta(days=2))
            assert driver.exists(chunk.path)
            driver.clean_partial_uploads(timedelta(0))
            assert not driver.exists(chunk.path)
            assert driver.get_content(path) == parts[0]
        driver.remove(path)
        assert not driver.exists(path)

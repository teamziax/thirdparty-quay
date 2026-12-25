import base64
import json
from contextlib import nullcontext
from io import BytesIO
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import boto3
import pytest
from botocore.exceptions import ClientError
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


def backend(settings, signing_key, queue=None):
    pem = signing_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    provider = Mock()
    provider.get_volume_file.return_value = BytesIO(pem)
    driver = get_storage_driver("rgw", queue, provider, None, ["CloudFlareStorage", settings])
    provider.get_volume_file.assert_called_once_with("quay-blobs.pem", mode="rb")
    return driver


@pytest.fixture
def staging(settings, signing_key):
    driver = backend(settings, signing_key)
    driver._cloud_conn = Mock()
    driver._initialized = True
    return driver


@pytest.mark.parametrize("length", [-1, 0])
def test_empty_final_put_preserves_staging(staging, length):
    upload_id, metadata = staging.initiate_chunked_upload()
    _, metadata, _ = staging.stream_upload_chunk(upload_id, 0, 3, BytesIO(b"abc"), metadata)
    client = staging.get_cloud_conn()
    client.reset_mock()
    result = staging.stream_upload_chunk(upload_id, 3, length, BytesIO(), metadata)
    assert result == (0, metadata, None)
    assert not client.mock_calls


@pytest.mark.parametrize("length", [-1, 3])
def test_single_put_respects_range_and_content_type(staging, length):
    upload_id, metadata = staging.initiate_chunked_upload()
    stream = BytesIO(b"abc" if length < 0 else b"abc-extra")
    size, updated, error = staging.stream_upload_chunk(
        upload_id, 7, length, stream, metadata, content_type="application/octet-stream"
    )
    assert size == stream.tell() == 3
    assert error is None
    assert not staging._chunk_list_from_metadata(metadata)
    chunk = staging._chunk_list_from_metadata(updated)[0]
    assert (chunk.offset, chunk.length) == (7, 3)
    client = staging.get_cloud_conn()
    client.put_object.assert_called_once_with(
        Bucket="test-bucket",
        Key=staging._init_path(chunk.path),
        Body=b"abc",
        ContentType="application/octet-stream",
    )
    client.create_multipart_upload.assert_not_called()


def test_parallel_parts_are_bounded_and_completed_in_order(staging):
    staging._part_size = 4
    client = staging.get_cloud_conn()
    client.create_multipart_upload.return_value = {"UploadId": "test"}
    stream = BytesIO(b"abcdefghij")
    second = Event()

    def upload_part(PartNumber, **kwargs):
        if PartNumber == 1:
            assert second.wait(timeout=5)
            # The third part cannot be read while the first two are outstanding.
            assert stream.tell() == 8
        elif PartNumber == 2:
            second.set()
        return {"ETag": kwargs["Body"].decode()}

    client.upload_part.side_effect = upload_part
    upload_id, metadata = staging.initiate_chunked_upload()
    size, updated, error = staging.stream_upload_chunk(upload_id, 0, -1, stream, metadata)
    assert (size, error) == (10, None)
    assert staging._chunk_list_from_metadata(updated)[0].length == 10
    assert client.complete_multipart_upload.call_args.kwargs["MultipartUpload"]["Parts"] == [
        {"PartNumber": 1, "ETag": "abcd"},
        {"PartNumber": 2, "ETag": "efgh"},
        {"PartNumber": 3, "ETag": "ij"},
    ]
    client.abort_multipart_upload.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        "put_object",
        "create_multipart_upload",
        "upload_part",
        "complete_multipart_upload",
        "truncated",
    ],
)
def test_failed_staging_never_advances_upload(staging, failure):
    staging._part_size = 4
    client = staging.get_cloud_conn()
    client.create_multipart_upload.return_value = {"UploadId": "test"}
    client.upload_part.return_value = {"ETag": "etag"}
    data = b"abc" if failure == "put_object" else b"abcdef"
    length = len(data)
    if failure == "truncated":
        length += 1
    else:
        operation = getattr(client, failure)
        operation.side_effect = ClientError({"Error": {"Code": "InternalError"}}, failure)
    upload_id, metadata = staging.initiate_chunked_upload()
    size, updated, error = staging.stream_upload_chunk(
        upload_id, 0, length, BytesIO(data), metadata
    )
    assert isinstance(error, (ClientError, IOError))
    assert size == 0
    assert updated == metadata
    if failure in ("upload_part", "complete_multipart_upload", "truncated"):
        client.abort_multipart_upload.assert_called_once()
    else:
        client.abort_multipart_upload.assert_not_called()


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
    assert driver.uses_chunk_cleanup_queue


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
        ([16 * 1024**2 + 37], False),
        ([5 * 1024**2, 5 * 1024**2, 32], False),
        ([5 * 1024**2, 6 * 1024**2, 32], True),
        ([5 * 1024**2, 6 * 1024**2], True),
        ([32, 16], True),
    ],
    ids=["single", "multipart", "uniform", "uneven", "larger-final", "small"],
)
def test_chunked_upload_and_delete(settings, signing_key, monkeypatch, sizes, reassemble):
    endpoint = "https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.r2.cloudflarestorage.com"
    monkeypatch.setenv("MOTO_S3_CUSTOM_ENDPOINTS", endpoint)
    monkeypatch.setenv("S3_IGNORE_SUBDOMAIN_BUCKETNAME", "true")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=settings["s3_bucket"])
        queue = Mock()
        put = Mock()
        queue.batch_insert.return_value = nullcontext(put)
        driver = backend(settings, signing_key, queue)
        upload_id, metadata = driver.initiate_chunked_upload()
        parts = []
        offset = 0
        for index, length in enumerate(sizes):
            part = bytes([index + 1]) * length
            parts.append(part)
            size, metadata, error = driver.stream_upload_chunk(
                upload_id, offset, len(part), BytesIO(part), metadata
            )
            assert size == len(part)
            assert error is None
            offset += size
        path = "sha256/aa/" + "a" * 64
        with patch.object(driver, "stream_write", wraps=driver.stream_write) as stream_write:
            enqueue = driver.complete_chunked_upload(upload_id, path, metadata)
            assert stream_write.called is reassemble
        queue.batch_insert.assert_not_called()
        chunks = driver._chunk_list_from_metadata(metadata)
        if reassemble:
            assert enqueue is None
        else:
            enqueue()
            jobs = [json.loads(call.args[1]) for call in put.call_args_list]
            assert [job["path"] for job in jobs] == [chunk.path for chunk in chunks]
            for job in jobs:
                driver.cleanup_queued_chunk(job["path"])
        assert not any(driver.exists(chunk.path) for chunk in chunks)
        assert driver.get_content(path) == b"".join(parts)
        driver.remove(path)
        assert not driver.exists(path)

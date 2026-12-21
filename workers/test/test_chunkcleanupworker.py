import datetime
from io import BytesIO
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from app import app as registry_app
from data.database import QueueItem, db
from data.queue import WorkQueue
from data.registry_model.blobuploader import (
    BlobDigestMismatchException,
    BlobUploadSettings,
    create_blob_upload,
    retrieve_blob_upload_manager,
    upload_blob,
)
from data.registry_model.registry_oci_model import OCIModel
from digest import digest_tools
from storage import DistributedStorage, FakeStorage, S3Storage, StorageContext
from test.fixtures import *
from workers.chunkcleanupworker import ChunkCleanupWorker, create_gunicorn_worker
from workers.queueworker import JobException

CONFIG = {"TESTING": True}
SETTINGS = BlobUploadSettings("2M", 3600)
CONTENT = b"already present"
DIGEST = digest_tools.sha256_digest(CONTENT)
FINAL_PATH = digest_tools.content_path(DIGEST)


@pytest.fixture()
def repository(initialized_db):
    return OCIModel().lookup_repository("devtable", "complex")


@pytest.fixture()
def queue(initialized_db):
    return WorkQueue("test_chunk_cleanup", registry_app.config["DB_TRANSACTION_FACTORY"])


@pytest.fixture()
def backend(queue):
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="test-chunks")
        context = StorageContext("local_us", queue, None, None)
        driver = S3Storage(context, "/registry", "test-chunks", s3_region="us-east-1")
        driver.put_content(FINAL_PATH, CONTENT)
        yield driver


@pytest.fixture()
def store(backend):
    storage = DistributedStorage({"local_us": backend}, ["local_us"])
    # Exercise the real commit boundary instead of the test suite's no-op transaction.
    with (
        patch("workers.chunkcleanupworker.storage", storage),
        patch("data.registry_model.blobuploader.db_transaction", db.atomic),
    ):
        yield storage


def test_duplicate_upload_cleanup(repository, store, backend, queue):
    started = create_blob_upload(repository, store, SETTINGS)
    started.upload_chunk(CONFIG, BytesIO(CONTENT[:3]))
    assert queue.num_alive_jobs([]) == 0

    upload = retrieve_blob_upload_manager(repository, started.blob_upload_id, store, SETTINGS)
    upload.upload_chunk(CONFIG, BytesIO(CONTENT[3:]), start_offset=3)
    chunks = backend._chunk_list_from_metadata(upload.blob_upload.storage_metadata)
    with patch.object(backend, "remove", side_effect=AssertionError("inline delete")):
        blob = upload.commit_to_blob(CONFIG, DIGEST)

    assert blob.digest == DIGEST
    assert len(chunks) == 2
    assert all(backend.exists(chunk.path) for chunk in chunks)
    assert queue.num_alive_jobs(["upload", "local_us", upload.blob_upload_id]) == 2

    # A preference change must not redirect cleanup to a different storage location.
    other = DistributedStorage({"other": FakeStorage(None), "local_us": backend}, ["other"])
    with patch("workers.chunkcleanupworker.storage", other):
        ChunkCleanupWorker(queue).poll_queue()

    assert not any(backend.exists(chunk.path) for chunk in chunks)
    assert backend.get_content(FINAL_PATH) == CONTENT
    assert queue.num_alive_jobs([]) == 0


def test_failed_enqueue_rolls_back_commit(repository, store, queue):
    upload = create_blob_upload(repository, store, SETTINGS)
    upload.upload_chunk(CONFIG, BytesIO(CONTENT))
    with patch.object(QueueItem, "insert_many", side_effect=RuntimeError("queue unavailable")):
        with pytest.raises(RuntimeError, match="queue unavailable"):
            upload.commit_to_blob(CONFIG, DIGEST)

    assert upload.committed_blob is None
    assert OCIModel().lookup_blob_upload(repository, upload.blob_upload_id) is not None
    assert queue.num_alive_jobs([]) == 0
    upload.cancel_upload()


@pytest.mark.parametrize(
    "operation,code", [("DeleteObject", "InternalError"), ("HeadBucket", "404")]
)
def test_delete_retry(repository, store, backend, queue, operation, code):
    with upload_blob(repository, store, SETTINGS) as upload:
        upload.upload_chunk(CONFIG, BytesIO(CONTENT))
        chunk = backend._chunk_list_from_metadata(upload.blob_upload.storage_metadata)[0]
        upload.commit_to_blob(CONFIG, DIGEST)

    worker = ChunkCleanupWorker(queue)
    # A fresh worker must check the bucket before it can delete a chunk.
    if operation == "HeadBucket":
        backend._initialized = False
    error = ClientError({"Error": {"Code": code}}, operation)
    with patch("botocore.client.BaseClient._make_api_call", side_effect=error) as request:
        worker.poll_queue()
        assert request.call_args.args[0] == operation
    assert backend.exists(chunk.path)
    assert queue.num_alive_jobs([]) == 1
    assert queue.get() is None

    if operation == "DeleteObject":
        # A previous attempt may have deleted the object before its response was lost.
        backend.remove(chunk.path)
    QueueItem.update(available_after=datetime.datetime.utcnow()).where(
        QueueItem.queue_name.startswith("test_chunk_cleanup/")
    ).execute()
    worker.poll_queue()
    assert queue.num_alive_jobs([]) == 0
    assert not backend.exists(chunk.path)
    assert backend.get_content(FINAL_PATH) == CONTENT


def test_digest_mismatch_and_cancel(repository, store, backend, queue):
    with upload_blob(repository, store, SETTINGS) as upload:
        upload.upload_chunk(CONFIG, BytesIO(CONTENT))
        chunk = backend._chunk_list_from_metadata(upload.blob_upload.storage_metadata)[0]
        with pytest.raises(BlobDigestMismatchException):
            upload.commit_to_blob(CONFIG, digest_tools.sha256_digest(b"different"))
    assert not backend.exists(chunk.path)
    assert queue.num_alive_jobs([]) == 0


def test_fresh_upload(repository, store, backend, queue):
    data = b"new"
    with upload_blob(repository, store, SETTINGS) as upload:
        upload.upload_chunk(CONFIG, BytesIO(data))
        blob = upload.commit_to_blob(CONFIG, digest_tools.sha256_digest(data))
    assert backend.get_content(blob.storage_path) == data
    assert queue.num_alive_jobs([]) == 0


def test_worker_guards(store, backend, queue):
    worker = ChunkCleanupWorker(queue)
    for location, path in [
        ("local_us", FINAL_PATH),
        ("local_us", "uploads/"),
        ("gone", FINAL_PATH),
    ]:
        with pytest.raises(JobException):
            worker.process_queue_item({"location": location, "path": path})
    assert backend.get_content(FINAL_PATH) == CONTENT

    with patch("workers.chunkcleanupworker.GunicornWorker") as factory:
        create_gunicorn_worker()
        assert factory.call_args.args[-1] is True
        with patch.dict(registry_app.config, {"ACCOUNT_RECOVERY_MODE": True}):
            create_gunicorn_worker()
            assert factory.call_args.args[-1] is False
        store.readonly_mode = True
        create_gunicorn_worker()
        assert factory.call_args.args[-1] is False

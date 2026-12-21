import logging
import time

from app import app, chunk_cleanup_queue, storage
from util.log import logfile_path
from workers.gunicorn_worker import GunicornWorker
from workers.queueworker import JobException, QueueWorker

logger = logging.getLogger(__name__)


POLL_PERIOD_SECONDS = 10


class ChunkCleanupWorker(QueueWorker):
    """
    Worker which cleans up chunks enqueued by the storage engine(s).

    Handles Swift segments and temporary objects from committed S3 uploads.
    """

    def process_queue_item(self, job_details):
        logger.debug("Got chunk cleanup queue item: %s", job_details)
        storage_location = job_details["location"]
        storage_path = job_details["path"]

        if storage_location not in storage.chunk_cleanup_locations:
            raise JobException("No chunk cleanup driver for the queued location")

        try:
            storage.cleanup_queued_chunk([storage_location], storage_path)
        except (IOError, ValueError) as exc:
            raise JobException(str(exc)) from exc


def _cleanup_enabled():
    """Run only where the registry can safely delete queued chunks."""
    return not app.config.get("ACCOUNT_RECOVERY_MODE", False) and bool(
        storage.chunk_cleanup_locations
    )


def create_gunicorn_worker():
    """
    follows the gunicorn application factory pattern, enabling
    a quay worker to run as a gunicorn worker thread.

    this is useful when utilizing gunicorn's hot reload in local dev.

    utilizing this method will enforce a 1:1 quay worker to gunicorn worker ratio.
    """
    worker = GunicornWorker(
        __name__,
        app,
        ChunkCleanupWorker(chunk_cleanup_queue, poll_period_seconds=POLL_PERIOD_SECONDS),
        _cleanup_enabled(),
    )
    return worker


if __name__ == "__main__":
    logging.config.fileConfig(logfile_path(debug=False), disable_existing_loggers=False)

    if not _cleanup_enabled():
        logger.debug("Chunk cleanup disabled; sleeping")
        while True:
            time.sleep(10000)

    logger.debug("Starting chunk cleanup worker")
    worker = ChunkCleanupWorker(chunk_cleanup_queue, poll_period_seconds=POLL_PERIOD_SECONDS)
    worker.start()

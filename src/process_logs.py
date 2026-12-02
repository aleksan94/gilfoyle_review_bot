import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from urllib.error import HTTPError

logger = logging.getLogger(__name__)
review_job = ContextVar("review_job", default=None)


@contextmanager
def model_request(operation, model, timeout, *, request_bytes=None):
    started = monotonic()
    job = review_job.get()
    logger.info("Model request started: job=%s operation=%s model=%r timeout=%ss request_bytes=%s",
                job, operation, model, timeout, request_bytes)
    try:
        yield
    except Exception as exc:
        logger.warning("Model request failed: job=%s operation=%s model=%r seconds=%.1f error_type=%s http_status=%s",
                       job, operation, model, monotonic() - started, type(exc).__name__,
                       exc.code if isinstance(exc, HTTPError) else "-")
        raise
    else:
        logger.info("Model request completed: job=%s operation=%s model=%r seconds=%.1f",
                    job, operation, model, monotonic() - started)

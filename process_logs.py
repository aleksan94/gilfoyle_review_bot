import logging
from contextlib import contextmanager
from time import monotonic
from urllib.error import HTTPError

logger = logging.getLogger(__name__)


@contextmanager
def model_request(operation, model, timeout):
    started = monotonic()
    logger.info("Model request started: operation=%s model=%r timeout=%ss", operation, model, timeout)
    try:
        yield
    except Exception as exc:
        logger.warning("Model request failed: operation=%s model=%r seconds=%.1f error_type=%s http_status=%s",
                       operation, model, monotonic() - started, type(exc).__name__,
                       exc.code if isinstance(exc, HTTPError) else "-")
        raise
    else:
        logger.info("Model request completed: operation=%s model=%r seconds=%.1f",
                    operation, model, monotonic() - started)

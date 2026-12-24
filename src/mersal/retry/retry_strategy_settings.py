from dataclasses import dataclass

from .error_handling.deadletter_queue_error_handler import DEFAULT_ERROR_DETAILS_MAX_BYTES

__all__ = ("RetryStrategySettings",)


@dataclass
class RetryStrategySettings:
    error_queue_name: str = "error"
    max_no_of_retries: int = 5
    retry_delay: float = 1.0
    """Seconds to wait before a failed message is retried, doubling with each failure.

    With the default `max_no_of_retries`, the defaults ride out an outage of about 15
    seconds. ``0`` retries immediately.

    The wait takes up one of the app's `max_parallelism` slots, so that an outage
    affecting every message slows the app down, rather than deadlettering its backlog.
    """
    max_retry_delay: float = 30.0
    """Upper limit of the delay before retrying a failed message, in seconds."""
    error_details_max_bytes: int | None = DEFAULT_ERROR_DETAILS_MAX_BYTES
    """Cap on the UTF-8 size of the ``error_details`` header a deadlettered message
    carries. The default suits the strictest common broker (GCP Pub/Sub allows 1024
    bytes per attribute). ``None`` disables the cap."""
    error_tracking_max_age_seconds: float = 1800.0
    """Evict a tracked message's error history once this long has passed since its last
    registered error, regardless of whether `clean_up` was ever called for it.

    A safety net for `InMemoryErrorTracker` against entries that never reach an explicit
    `clean_up` call (e.g. the message is redelivered to a different worker instance, or
    this instance is killed/restarted before the message next succeeds or is
    deadlettered) - mirrors Rebus's `InMemErrorTracker` age-based sweep.
    """
    error_tracking_sweep_interval_seconds: float = 60.0
    """How often `InMemoryErrorTracker` checks for entries older than
    `error_tracking_max_age_seconds`."""

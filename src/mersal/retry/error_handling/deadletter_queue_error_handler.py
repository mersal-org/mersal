from mersal.messages import TransportMessage
from mersal.transport import TransactionContext, Transport

__all__ = (
    "DEFAULT_ERROR_DETAILS_MAX_BYTES",
    "DeadletterQueueErrorHandler",
)


DEFAULT_ERROR_DETAILS_MAX_BYTES = 1024
"""Default cap on the UTF-8 size of the ``error_details`` header.

Brokers limit header sizes, and some limits are small: GCP Pub/Sub rejects any
attribute value over 1024 bytes. An oversized header makes the send to the error
queue fail, so the message is never deadlettered or acked and is redelivered
forever. The full exception belongs in the logs; the header is only a hint.
"""

_TRUNCATION_MARKER = "... [truncated]"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Return `text` cut so its UTF-8 encoding is at most `max_bytes`.

    A cut string ends with a marker, which counts toward `max_bytes`. A multi-byte
    character is never split.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = _TRUNCATION_MARKER.encode("utf-8")
    if max_bytes <= len(marker):
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    head = encoded[: max_bytes - len(marker)].decode("utf-8", errors="ignore")
    return head + _TRUNCATION_MARKER


class DeadletterQueueErrorHandler:
    def __init__(
        self,
        transport: Transport,
        error_queue_name: str,
        error_details_max_bytes: int | None = DEFAULT_ERROR_DETAILS_MAX_BYTES,
    ) -> None:
        """Send poison messages to `error_queue_name`.

        Args:
            transport: The transport that sends to the error queue.
            error_queue_name: Address of the error queue.
            error_details_max_bytes: Cap on the UTF-8 size of the ``error_details``
                header. ``None`` disables the cap; use it only when the broker
                accepts headers of any size.
        """
        self.error_queue_name = error_queue_name
        self.transport = transport
        self.error_details_max_bytes = error_details_max_bytes

    async def handle_poison_message(
        self,
        message: TransportMessage,
        transaction_context: TransactionContext,
        exception: Exception,
    ) -> None:
        error_details = str(exception)
        if self.error_details_max_bytes is not None:
            error_details = _truncate_utf8(error_details, self.error_details_max_bytes)
        headers = message.headers
        headers["error_details"] = error_details
        await self.transport.send(self.error_queue_name, message, transaction_context)

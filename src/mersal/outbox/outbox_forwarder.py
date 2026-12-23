from anyio import create_task_group, fail_after

from mersal.logging import Logger
from mersal.outbox.outbox_message import OutboxMessage
from mersal.outbox.outbox_storage import OutboxStorage
from mersal.threading.periodic_async_task_factory import PeriodicAsyncTaskFactory
from mersal.transport import TransactionScope, Transport

__all__ = ("OutboxForwarder",)


_FINALIZE_TIMEOUT = 10
"""Seconds allowed for completing and closing a batch, which stopping the forwarder doesn't interrupt."""


class OutboxForwarder:
    """Send messages stored in the outbox.

    The outbox is checked at a fixed period and, when it has messages, batches are
    sent until it's empty. Messages of a batch are sent concurrently, each in its own
    transaction. One that fails stays in the outbox without affecting the others, and
    the storage decides when to provide it again and when to give up on it.

    Delivery is at least once: a crash after sending a message but before completing
    it in the storage causes it to be sent again.
    """

    def __init__(
        self,
        periodic_task_factory: PeriodicAsyncTaskFactory,
        transport: Transport,
        outbox_storage: OutboxStorage,
        logger: Logger,
        forwarding_period: float = 1,
    ) -> None:
        """Initialize ``OutboxForwader``.

        Args:
            periodic_task_factory: Creates an instance of :class:`PeriodicAsyncTask <.threading.PeriodicAsyncTask>`.
                                  The instance is responsible for running the periodic query & send.
            transport: The relevant :class:`Transport <.transport.Transport>`.
            outbox_storage: A storage for outbox messages that implements :class:`OutboxStorage <.outbox.OutboxStorage>`.
            logger: Logger instance.
            forwarding_period: Period for rechecking the outbox storage (in seconds). Default to 1 second.
        """
        self.transport = transport
        self.outbox_storage = outbox_storage
        self.forwader = periodic_task_factory.__call__("Outbox-Forwader", self._run, forwarding_period)
        self._logger = logger

    async def start(self) -> None:
        await self.forwader.start()

    async def stop(self) -> None:
        await self.forwader.stop()

    async def _run(self) -> None:
        # A batch with failures ends the run, so failing messages are retried at
        # most once per period even if the storage has no delay of its own.
        while await self._forward_next_batch():
            pass

    async def _forward_next_batch(self) -> bool:
        """Send a batch, returning whether it had messages and all of them were sent."""
        batch = await self.outbox_storage.get_next_message_batch()
        sent: list[OutboxMessage] = []
        failed: list[OutboxMessage] = []

        async def forward(message: OutboxMessage) -> None:
            (sent if await self._send(message) else failed).append(message)

        try:
            if not len(batch):
                self._logger.debug("outbox.batch.empty")
                return False
            self._logger.debug("outbox.batch.send", batch_size=len(batch))
            async with create_task_group() as task_group:
                for message in batch:
                    _ = task_group.start_soon(forward, message)
        finally:
            # Shielded so that stopping mid-batch neither forgets what was already
            # sent nor leaves the storage's resources (e.g. row locks) held.
            with fail_after(_FINALIZE_TIMEOUT, shield=True):
                try:
                    if sent or failed:
                        for message in await batch.settle(sent, failed):
                            self._logger.error(
                                "outbox.message.gave_up",
                                outbox_message_id=message.outbox_message_id,
                                destination_address=message.destination_address,
                            )
                finally:
                    await batch.close()

        self._logger.debug("outbox.batch.sent", batch_size=len(batch), sent=len(sent))
        return len(sent) == len(batch)

    async def _send(self, message: OutboxMessage) -> bool:
        try:
            async with TransactionScope() as scope:
                await self.transport.send(
                    destination_address=message.destination_address,
                    message=message.transport_message(),
                    transaction_context=scope.transaction_context,
                )
                # Transports may only buffer in `send`, and publish here.
                await scope.complete()
        except Exception:
            self._logger.exception(
                "outbox.message.send.error",
                outbox_message_id=message.outbox_message_id,
                destination_address=message.destination_address,
                previous_attempts=message.attempts,
            )
            return False
        return True

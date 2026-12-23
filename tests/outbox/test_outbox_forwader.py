from collections.abc import Sequence
from typing import Any, ClassVar

import anyio
import anyio.lowlevel
import pytest

from mersal.logging.null_logger import NullLogger
from mersal.messages import MessageHeaders
from mersal.outbox import OutboxMessage, OutboxMessageBatch, OutboxStorage
from mersal.outbox.in_memory import InMemoryOutboxStorage
from mersal.outbox.outbox_forwarder import OutboxForwarder
from mersal.testing.core.test_doubles import (
    OutboxStorageTestDouble,
    OutgoingMessageBuilder,
    TransportMessageBuilder,
    TransportTestDouble,
)
from mersal.threading.anyio.anyio_periodic_async_task_factory import (
    AnyIOPeriodicTaskFactory,
)
from mersal.transport import OutgoingMessage, TransactionContext
from mersal.transport.default_transaction_context import DefaultTransactionContext

__all__ = ("TestOutboxForwader",)


pytestmark = pytest.mark.anyio


class FailingTransport(TransportTestDouble):
    """Fails on publishing, after `send` has returned, as broker transports do."""

    def __init__(self, fail_for: set[str]) -> None:
        super().__init__()
        self.fail_for = fail_for
        self.attempts: list[str] = []
        self.delivered: list[str] = []

    async def send_outgoing_messages(
        self, outgoing_message: list[OutgoingMessage], transaction_context: TransactionContext
    ) -> None:
        for message in outgoing_message:
            self.attempts.append(message.destination_address)
            if message.destination_address in self.fail_for:
                raise RuntimeError("publish failed")
            if message.destination_address == "blocks":
                await anyio.sleep_forever()
            self.delivered.append(message.destination_address)


class BatchedStorage(OutboxStorageTestDouble):
    """Provides at most `batch_size` messages, recording completed messages and closed batches."""

    def __init__(self, addresses: list[str], batch_size: int = 100, *, partial: bool = True) -> None:
        super().__init__()
        self.pending = [
            OutboxMessage(address, MessageHeaders(), b"", outbox_message_id=i) for i, address in enumerate(addresses)
        ]
        self.batch_size = batch_size
        self.partial = partial
        self.opened = 0
        self.closed = 0
        self.failed: list[str] = []

    async def get_next_message_batch(self) -> OutboxMessageBatch:
        self.opened += 1
        messages = self.pending[: self.batch_size]

        async def settle(sent: Sequence[OutboxMessage], failed: Sequence[OutboxMessage]) -> Sequence[OutboxMessage]:
            await anyio.lowlevel.checkpoint()
            self.failed.extend(x.destination_address for x in failed)
            gave_up = [x for x in failed if x.destination_address == "hopeless"]
            self.pending = [x for x in self.pending if x not in sent and x not in gave_up]
            return gave_up

        async def complete() -> None:
            _ = await settle(messages, [])

        async def close() -> None:
            await anyio.lowlevel.checkpoint()
            self.closed += 1

        return OutboxMessageBatch(messages, complete, close, settle if self.partial else None)


def _forwarder(transport: TransportTestDouble, storage: OutboxStorage, period: float = 60) -> OutboxForwarder:
    logger = NullLogger()
    return OutboxForwarder(AnyIOPeriodicTaskFactory(logger=logger), transport, storage, logger, period)


class TestOutboxForwader:
    async def test_it_forwards_stored_outbox_messages_to_transport(self):
        transport = TransportTestDouble()

        outbox_storage = OutboxStorageTestDouble()
        destination_address = "sun"
        _messages = [
            OutgoingMessageBuilder.build(
                destination_address=destination_address,
                transport_message=TransportMessageBuilder.build(),
            ),
            OutgoingMessageBuilder.build(
                destination_address=destination_address,
                transport_message=TransportMessageBuilder.build(),
            ),
        ]
        await outbox_storage.save(_messages, DefaultTransactionContext())
        subject = OutboxForwarder(
            periodic_task_factory=AnyIOPeriodicTaskFactory(logger=NullLogger()),
            transport=transport,
            outbox_storage=outbox_storage,
            logger=NullLogger(),
            forwarding_period=0.1,
        )
        await subject.start()
        await anyio.sleep(0.5)
        await subject.stop()

        sent_messages = [message for outgoing, _ in transport.sent_messages for message in outgoing]
        assert [x.transport_message.headers.message_id for x in sent_messages] == [
            x.transport_message.headers.message_id for x in _messages
        ]

    async def test_completes_and_closes_batch(self):
        transport = TransportTestDouble()
        outbox_batch_completion_called = False
        outbox_batch_close_called = False

        def outbox_batch_completion_action():
            nonlocal outbox_batch_completion_called
            outbox_batch_completion_called = True

        def outbox_batch_close_action():
            nonlocal outbox_batch_close_called
            outbox_batch_close_called = True

        outbox_storage = OutboxStorageTestDouble()
        outbox_storage._complete_action = outbox_batch_completion_action
        outbox_storage._close_action = outbox_batch_close_action
        _messages = [
            OutgoingMessageBuilder.build(
                transport_message=TransportMessageBuilder.build(),
            ),
        ]
        await outbox_storage.save(_messages, DefaultTransactionContext())
        subject = OutboxForwarder(
            periodic_task_factory=AnyIOPeriodicTaskFactory(logger=NullLogger()),
            transport=transport,
            outbox_storage=outbox_storage,
            logger=NullLogger(),
            forwarding_period=0.1,
        )
        await subject.start()
        await anyio.sleep(0.5)
        await subject.stop()

        assert outbox_batch_completion_called
        assert outbox_batch_close_called

    async def test_empty_batch(self):
        transport = TransportTestDouble()
        outbox_batch_completion_called = False
        outbox_batch_close_called = False

        def outbox_batch_completion_action():
            nonlocal outbox_batch_completion_called
            outbox_batch_completion_called = True

        def outbox_batch_close_action():
            nonlocal outbox_batch_close_called
            outbox_batch_close_called = True

        outbox_storage = OutboxStorageTestDouble()
        outbox_storage._complete_action = outbox_batch_completion_action
        outbox_storage._close_action = outbox_batch_close_action
        _messages = []
        await outbox_storage.save(_messages, DefaultTransactionContext())
        subject = OutboxForwarder(
            periodic_task_factory=AnyIOPeriodicTaskFactory(logger=NullLogger()),
            transport=transport,
            outbox_storage=outbox_storage,
            logger=NullLogger(),
            forwarding_period=0.1,
        )
        await subject.start()
        await anyio.sleep(0.5)
        await subject.stop()

        assert not transport.sent_messages
        assert not outbox_batch_completion_called
        assert outbox_batch_close_called

    async def test_failing_message_does_not_affect_the_rest_of_its_batch(self):
        transport = FailingTransport(fail_for={"bad"})
        storage = BatchedStorage(["a", "bad", "b"])
        subject = _forwarder(transport, storage)

        await subject._run()

        assert transport.delivered == ["a", "b"]
        assert [x.destination_address for x in storage.pending] == ["bad"]
        # Not retried within the same run
        assert transport.attempts.count("bad") == 1
        assert storage.failed == ["bad"]

        transport.fail_for = set()
        await subject._run()

        assert transport.delivered == ["a", "b", "bad"]
        assert not storage.pending
        assert storage.opened == storage.closed

    async def test_logs_messages_the_storage_gave_up_on(self):
        class RecordingLogger(NullLogger):
            errors: ClassVar[list[tuple[str, Any]]] = []

            def error(self, event: str, **kwargs: Any) -> None:
                self.errors.append((event, kwargs["destination_address"]))

        transport = FailingTransport(fail_for={"bad", "hopeless"})
        storage = BatchedStorage(["bad", "hopeless"])
        logger = RecordingLogger()

        await OutboxForwarder(AnyIOPeriodicTaskFactory(logger=logger), transport, storage, logger)._run()

        assert logger.errors == [("outbox.message.gave_up", "hopeless")]

    async def test_drains_the_outbox_in_one_run(self):
        transport = FailingTransport(fail_for=set())
        storage = BatchedStorage([str(i) for i in range(5)], batch_size=2)

        await _forwarder(transport, storage)._run()

        assert transport.delivered == [str(i) for i in range(5)]
        assert not storage.pending
        assert storage.opened == storage.closed

    async def test_storage_without_partial_completion_keeps_the_whole_batch_on_failure(self):
        transport = FailingTransport(fail_for={"bad"})
        storage = BatchedStorage(["a", "bad"], partial=False)
        subject = _forwarder(transport, storage)

        await subject._run()
        assert len(storage.pending) == 2

        transport.fail_for = set()
        await subject._run()
        assert not storage.pending

    async def test_stopping_mid_batch_completes_sent_messages_and_closes_the_batch(self):
        transport = FailingTransport(fail_for=set())
        storage = BatchedStorage(["a", "blocks"])
        subject = _forwarder(transport, storage, period=0.01)

        await subject.start()
        with anyio.fail_after(3):
            while "blocks" not in transport.attempts:
                await anyio.sleep(0.01)
        await subject.stop()

        assert [x.destination_address for x in storage.pending] == ["blocks"]
        # Being interrupted isn't a failed attempt
        assert storage.failed == []
        assert storage.opened == storage.closed

    async def test_in_memory_storage_does_not_provide_sent_messages_again(self):
        transport = FailingTransport(fail_for=set())
        storage = InMemoryOutboxStorage()
        message = OutgoingMessageBuilder.build(
            destination_address="a", transport_message=TransportMessageBuilder.build()
        )
        await storage.save([message], DefaultTransactionContext())
        subject = _forwarder(transport, storage)

        await subject._run()
        await subject._run()

        assert transport.delivered == ["a"]

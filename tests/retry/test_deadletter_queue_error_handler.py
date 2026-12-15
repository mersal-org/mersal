import pytest

from mersal.retry import DeadletterQueueErrorHandler
from mersal.testing.core.test_doubles import TransportMessageBuilder
from mersal.transport import (
    TransactionScope,
)
from mersal.transport.in_memory import (
    InMemoryNetwork,
    InMemoryTransport,
    InMemoryTransportConfig,
)

__all__ = ("TestDeadletterQueueErrorHandler",)


pytestmark = pytest.mark.anyio


class TestDeadletterQueueErrorHandler:
    async def test_it_sends_the_poison_message_to_the_deadletter_queue(self):
        network = InMemoryNetwork()
        transport = InMemoryTransport(InMemoryTransportConfig(network, "moon"))
        error_queue_name = "e"
        subject = DeadletterQueueErrorHandler(transport=transport, error_queue_name=error_queue_name)

        transport_message = TransportMessageBuilder.build()
        exception = Exception()
        assert not network.get_next(error_queue_name)
        async with TransactionScope() as scope:
            await subject.handle_poison_message(transport_message, scope.transaction_context, exception)
            await scope.complete()

        received_message = network.get_next(error_queue_name)
        assert received_message
        assert received_message == transport_message
        assert received_message.headers.get("error_details") == str(exception)

    async def test_it_truncates_error_details_to_the_byte_cap(self):
        network = InMemoryNetwork()
        transport = InMemoryTransport(InMemoryTransportConfig(network, "moon"))
        subject = DeadletterQueueErrorHandler(transport=transport, error_queue_name="e", error_details_max_bytes=100)

        # "é" is two bytes in UTF-8, so a byte cut can land mid-character.
        exception = Exception("é" * 1000)
        async with TransactionScope() as scope:
            await subject.handle_poison_message(TransportMessageBuilder.build(), scope.transaction_context, exception)
            await scope.complete()

        received_message = network.get_next("e")
        assert received_message
        error_details = received_message.headers["error_details"]
        assert len(error_details.encode("utf-8")) <= 100
        assert error_details.startswith("é")
        assert error_details.endswith("... [truncated]")

    async def test_it_leaves_error_details_under_the_cap_untouched(self):
        network = InMemoryNetwork()
        transport = InMemoryTransport(InMemoryTransportConfig(network, "moon"))
        subject = DeadletterQueueErrorHandler(transport=transport, error_queue_name="e", error_details_max_bytes=100)

        exception = Exception("x" * 100)
        async with TransactionScope() as scope:
            await subject.handle_poison_message(TransportMessageBuilder.build(), scope.transaction_context, exception)
            await scope.complete()

        received_message = network.get_next("e")
        assert received_message
        assert received_message.headers["error_details"] == "x" * 100

    async def test_it_caps_error_details_at_1024_bytes_by_default(self):
        network = InMemoryNetwork()
        transport = InMemoryTransport(InMemoryTransportConfig(network, "moon"))
        subject = DeadletterQueueErrorHandler(transport=transport, error_queue_name="e")

        exception = Exception("x" * 900_000)
        async with TransactionScope() as scope:
            await subject.handle_poison_message(TransportMessageBuilder.build(), scope.transaction_context, exception)
            await scope.complete()

        received_message = network.get_next("e")
        assert received_message
        assert len(received_message.headers["error_details"].encode("utf-8")) == 1024

    async def test_it_does_not_truncate_when_the_cap_is_disabled(self):
        network = InMemoryNetwork()
        transport = InMemoryTransport(InMemoryTransportConfig(network, "moon"))
        subject = DeadletterQueueErrorHandler(transport=transport, error_queue_name="e", error_details_max_bytes=None)

        exception = Exception("x" * 5000)
        async with TransactionScope() as scope:
            await subject.handle_poison_message(TransportMessageBuilder.build(), scope.transaction_context, exception)
            await scope.complete()

        received_message = network.get_next("e")
        assert received_message
        assert received_message.headers["error_details"] == "x" * 5000

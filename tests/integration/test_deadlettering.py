import anyio
import pytest

from mersal.activation import BuiltinHandlerActivator
from mersal.core.app import Mersal
from mersal.messages import TransportMessage
from mersal.retry import RetryStrategySettings
from mersal.testing.core.messages import BasicMessageA
from mersal.testing.core.test_doubles.retry.error_handler_spy import ErrorHandlerSpy
from mersal.transport import TransactionContext
from mersal.transport.in_memory import InMemoryNetwork
from mersal.transport.in_memory.in_memory_transport_plugin import (
    InMemoryTransportPluginConfig,
)

__all__ = ("TestDeadletteringIntegration",)


pytestmark = pytest.mark.anyio


class _RecoveringErrorHandler(ErrorHandlerSpy):
    """Throws the first few times, as if the error queue was unavailable for a while."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures_left = failures

    async def handle_poison_message(
        self, message: TransportMessage, transaction_context: TransactionContext, exception: Exception
    ) -> None:
        if self.failures_left:
            self.failures_left -= 1
            raise ConnectionError("error queue unavailable")
        await super().handle_poison_message(message, transaction_context, exception)


class TestDeadletteringIntegration:
    async def test_message_is_not_lost_when_the_error_handler_throws(self):
        network = InMemoryNetwork()
        activator = BuiltinHandlerActivator()
        handled = 0

        async def failing_handler(_: BasicMessageA) -> None:
            nonlocal handled
            handled += 1
            raise ValueError("handler failed")

        activator.register(BasicMessageA, lambda _, __: failing_handler)
        error_handler = _RecoveringErrorHandler(failures=2)
        app = Mersal(
            "m1",
            activator,
            plugins=[InMemoryTransportPluginConfig(network, "test-queue").plugin],
            error_handler=error_handler,
            retry_strategy_settings=RetryStrategySettings(max_no_of_retries=3),
        )

        async with app:
            await app.send_local(BasicMessageA())
            with anyio.fail_after(5):
                while not error_handler.poisonous_messages:
                    await anyio.sleep(0.01)
            await anyio.sleep(0.1)

        # Redelivered after each failure to deadletter it, then deadlettered once
        assert handled == 5
        assert [len(x) for x in error_handler.poisonous_messages.values()] == [1]
        assert network.queue_count("test-queue") == 0

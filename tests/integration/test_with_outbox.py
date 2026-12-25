from collections.abc import Sequence
from functools import partial

import anyio
import pytest

from mersal.activation import BuiltinHandlerActivator
from mersal.core import run_apps
from mersal.core.app import Mersal
from mersal.idempotency import MessageTracker
from mersal.outbox.config import OutboxConfig
from mersal.outbox.outbox_forwarder import OutboxForwarder
from mersal.outbox.outbox_storage import OutboxStorage
from mersal.outbox.plugin import OutboxPlugin
from mersal.persistence.in_memory.in_memory_message_tracker import (
    InMemoryMessageTracker,
)
from mersal.retry import RetryStrategySettings
from mersal.testing.core.message_handlers.message_handler_that_counts import (
    MessageHandlerThatCounts,
)
from mersal.testing.core.message_handlers.message_handler_that_sends_local_messages import (
    MessageHandlerThatSendsLocalMessages,
    MessageThatSendsMultipleMessages,
)
from mersal.testing.core.messages import BasicMessageA, BasicMessageB
from mersal.testing.core.test_doubles.outbox.outbox_storage_test_double import (
    OutboxStorageTestDouble,
)
from mersal.testing.core.test_doubles.unit_of_work.unit_of_work_test_helper import UnitOfWorkTestHelper
from mersal.transport import OutgoingMessage, TransactionContext
from mersal.transport.in_memory import InMemoryNetwork
from mersal.transport.in_memory.in_memory_transport_plugin import (
    InMemoryTransportPluginConfig,
)
from mersal.unit_of_work import UnitOfWorkConfig

__all__ = ("TestOutboxIntegration",)


pytestmark = pytest.mark.anyio


class TestOutboxIntegration:
    @pytest.fixture
    def outbox_storage(self) -> OutboxStorageTestDouble:
        return OutboxStorageTestDouble()

    @pytest.fixture
    def outbox_config(self, outbox_storage: OutboxStorage) -> OutboxConfig:
        return OutboxConfig(storage=outbox_storage)

    @pytest.fixture
    def message_tracker(self) -> MessageTracker:
        return InMemoryMessageTracker()

    async def test_message_storage_and_forwarding(
        self, outbox_storage: OutboxStorageTestDouble, outbox_config: OutboxConfig
    ):
        network = InMemoryNetwork()
        queue_address = "test-queue"
        activator = BuiltinHandlerActivator()
        activator.register(
            MessageThatSendsMultipleMessages,
            lambda _, mersal: MessageHandlerThatSendsLocalMessages(mersal=mersal),
        )
        handler_for_message_a = MessageHandlerThatCounts()
        handler_for_message_b = MessageHandlerThatCounts()
        activator.register(BasicMessageA, lambda _, __: handler_for_message_a)
        activator.register(BasicMessageB, lambda _, __: handler_for_message_b)
        plugins = [
            InMemoryTransportPluginConfig(network, queue_address).plugin,
            OutboxPlugin(outbox_config),
        ]
        app = Mersal("m1", activator, plugins=plugins)
        stop = anyio.Event()

        async with anyio.create_task_group() as tg:
            tg.start_soon(partial(run_apps, [app], stop=stop, handle_signals=False))
            await anyio.sleep(0.1)
            message = MessageThatSendsMultipleMessages(sent_messages=[BasicMessageA(), BasicMessageB()])
            await app.send_local(message)

            await anyio.sleep(0.5)
            assert len(outbox_storage.saved_outgoing_messages) == 1
            assert len(outbox_storage.saved_outgoing_messages[0]) == 2
            await anyio.sleep(1.1)
            assert len(outbox_storage.saved_outgoing_messages) == 0
            assert handler_for_message_a.count == 1
            assert handler_for_message_b.count == 1
            stop.set()

    async def test_an_app_that_does_not_forward_leaves_its_messages_to_one_that_does(self):
        network = InMemoryNetwork()
        outbox_storage = OutboxStorageTestDouble()
        handler = MessageHandlerThatCounts()
        activator = BuiltinHandlerActivator()
        activator.register(
            MessageThatSendsMultipleMessages,
            lambda _, mersal: MessageHandlerThatSendsLocalMessages(mersal=mersal),
        )
        activator.register(BasicMessageA, lambda _, __: handler)
        app = Mersal(
            "app",
            activator,
            plugins=[InMemoryTransportPluginConfig(network, "app").plugin],
            outbox=OutboxConfig(storage=outbox_storage, forward=False),
        )
        relay = Mersal(
            "relay",
            BuiltinHandlerActivator(),
            plugins=[InMemoryTransportPluginConfig(network, "relay").plugin],
            outbox=OutboxConfig(storage=outbox_storage, forwarding_period=0.05),
        )
        assert not app.configurator.is_registered(OutboxForwarder)

        async with app:
            await app.send_local(MessageThatSendsMultipleMessages(sent_messages=[BasicMessageA()]))
            await anyio.sleep(1.3)
            assert len(outbox_storage.saved_outgoing_messages) == 1
            assert handler.count == 0

            async with relay:
                with anyio.fail_after(3):
                    while not handler.count:
                        await anyio.sleep(0.02)

        assert handler.count == 1

    async def test_message_is_deadlettered_when_the_outbox_cannot_be_saved(self):
        class FailingOutboxStorage(OutboxStorageTestDouble):
            async def save(
                self, outgoing_messages: Sequence[OutgoingMessage], transaction_context: TransactionContext
            ) -> None:
                raise PermissionError("permission denied for table outbox")

        network = InMemoryNetwork()
        activator = BuiltinHandlerActivator()
        handled = 0

        def handler_factory(_, mersal):
            nonlocal handled
            handled += 1
            return MessageHandlerThatSendsLocalMessages(mersal=mersal)

        activator.register(MessageThatSendsMultipleMessages, handler_factory)
        uow = UnitOfWorkTestHelper()
        app = Mersal(
            "m1",
            activator,
            plugins=[
                InMemoryTransportPluginConfig(network, "test-queue").plugin,
                OutboxPlugin(OutboxConfig(storage=FailingOutboxStorage())),
                UnitOfWorkConfig(
                    uow_factory=uow.uow_factory,
                    commit_action=uow.commit_action,
                    rollback_action=uow.rollback_action,
                    close_action=uow.close_action,
                    commit_with_transaction=True,
                ).plugin,
            ],
            retry_strategy_settings=RetryStrategySettings(error_queue_name="error", max_no_of_retries=3, retry_delay=0),
        )

        async with app:
            await app.send_local(MessageThatSendsMultipleMessages(sent_messages=[BasicMessageA()]))
            await anyio.sleep(0.5)

        assert handled == 3
        assert (uow.committed, uow.rollbacked, uow.closed) == (0, 3, 3)
        deadlettered = network.get_next("error")
        assert deadlettered
        assert "permission denied" in deadlettered.headers["error_details"]
        assert network.get_next("error") is None

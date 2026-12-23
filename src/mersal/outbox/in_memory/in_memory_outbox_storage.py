from collections.abc import Sequence
from itertools import count

from mersal.outbox.outbox_message import OutboxMessage
from mersal.outbox.outbox_message_batch import OutboxMessageBatch
from mersal.outbox.outbox_storage import OutboxStorage
from mersal.serialization import MessageHeadersSerializer
from mersal.transport import OutgoingMessage, TransactionContext

__all__ = ("InMemoryOutboxStorage",)


class InMemoryOutboxStorage(OutboxStorage):
    def __init__(self) -> None:
        self._store: dict[int, OutboxMessage] = {}
        self._ids = count(1)
        self.headers_serializer: MessageHeadersSerializer

    async def save(
        self,
        outgoing_messages: Sequence[OutgoingMessage],
        transaction_context: TransactionContext,
    ) -> None:
        for message in outgoing_messages:
            _id = next(self._ids)
            self._store[_id] = OutboxMessage(
                outbox_message_id=_id,
                destination_address=message.destination_address,
                headers=message.transport_message.headers,
                body=message.transport_message.body,
            )

    async def get_next_message_batch(self) -> OutboxMessageBatch:
        batch = list(self._store.values())

        async def settle(sent: Sequence[OutboxMessage], failed: Sequence[OutboxMessage]) -> Sequence[OutboxMessage]:
            for message in sent:
                if message.outbox_message_id is not None:
                    self._store.pop(message.outbox_message_id, None)
            for message in failed:
                message.attempts += 1
            return []

        async def complete() -> None:
            _ = await settle(batch, [])

        async def close() -> None:
            pass

        return OutboxMessageBatch(batch, complete, close, settle)

    async def __call__(self) -> None: ...

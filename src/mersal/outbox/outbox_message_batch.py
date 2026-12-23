from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from typing import TypeAlias, overload

from mersal.outbox.outbox_message import OutboxMessage
from mersal.types import AsyncAnyCallable

__all__ = ("OutboxMessage", "OutboxMessageBatch")


OutboxSettleAction: TypeAlias = Callable[
    [Sequence[OutboxMessage], Sequence[OutboxMessage]], Awaitable[Sequence[OutboxMessage]]
]


class OutboxMessageBatch(Sequence[OutboxMessage]):
    def __init__(
        self,
        messages: Iterable[OutboxMessage],
        complete_action: AsyncAnyCallable,
        close_action: AsyncAnyCallable,
        settle_action: OutboxSettleAction | None = None,
    ) -> None:
        """Initialize ``OutboxMessageBatch``.

        Args:
            messages: Messages in the batch.
            complete_action: Completes every message in the batch.
            close_action: Releases anything held for the batch (e.g. a database transaction).
                          It's called for every batch, including empty and failed ones.
            settle_action: Given the messages that were sent and those that failed, completes the
                           former and records a failed attempt for the latter. Returns the failed
                           messages that won't be provided again. A storage that doesn't set it can
                           only complete a batch as a whole, so a single failing message causes
                           the entire batch to be sent again.
        """
        self._messages = list(messages)
        self._complete_action = complete_action
        self._close_action = close_action
        self._settle_action = settle_action

    async def complete(self) -> None:
        """Complete every message in the batch."""
        await self._complete_action()

    async def settle(self, sent: Sequence[OutboxMessage], failed: Sequence[OutboxMessage]) -> Sequence[OutboxMessage]:
        """Complete `sent` and record a failed attempt for `failed`.

        Messages of the batch in neither (e.g. sending was interrupted) are left as they are.

        Returns:
            Messages in `failed` that the storage gave up on, so they won't be provided again.
        """
        if self._settle_action is not None:
            return await self._settle_action(sent, failed)
        if len(sent) == len(self._messages):
            await self.complete()
        return []

    async def close(self) -> None:
        """Release anything held for the batch."""
        await self._close_action()

    def __len__(self) -> int:
        return len(self._messages)

    def __iter__(self) -> Iterator[OutboxMessage]:
        return iter(self._messages)

    @overload
    def __getitem__(self, index: int) -> OutboxMessage: ...
    @overload
    def __getitem__(self, index: slice) -> Sequence[OutboxMessage]: ...
    def __getitem__(self, index: int | slice) -> OutboxMessage | Sequence[OutboxMessage]:
        return self._messages[index]

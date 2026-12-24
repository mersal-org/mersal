import pdb  # noqa: T100
import sys
from copy import deepcopy
from functools import partial
from typing import Any

from anyio import Event, move_on_after, sleep_forever

from mersal.logging import Logger
from mersal.messages import TransportMessage
from mersal.pipeline import IncomingStepContext
from mersal.pipeline.step_context import RETRY_ATTEMPTS_KEY, WORKER_STOPPING_KEY
from mersal.transport import TransactionContext
from mersal.transport.transaction_scope import TransactionScope
from mersal.types import AsyncAnyCallable

from .error_handling.error_handler import ErrorHandler
from .error_tracking.error_tracker import ErrorTracker
from .fail_fast.fail_fast_checker import FailFastChecker
from .retry_step import RetryStep

__all__ = ("DefaultRetryStep",)


class DefaultRetryStep(RetryStep):
    def __init__(
        self,
        error_tracker: ErrorTracker,
        error_handler: ErrorHandler,
        fail_fast_checker: FailFastChecker,
        pdb_on_exception: bool,
        logger: Logger,
        retry_delay: float = 0,
        max_retry_delay: float = 30,
    ) -> None:
        self.logger = logger
        self.error_tracker = error_tracker
        self.error_handler = error_handler
        self.fail_fast_checker = fail_fast_checker
        self.pdb_on_exception = pdb_on_exception
        self.retry_delay = retry_delay
        self.max_retry_delay = max_retry_delay

    async def __call__(self, context: IncomingStepContext, next_step: AsyncAnyCallable) -> None:
        transport_message = context.load(TransportMessage)

        transaction_context: TransactionContext = context.load(TransactionContext)  # type: ignore[type-abstract]

        message_id: Any = transport_message.headers.message_id

        try:
            await next_step()
            # Committed here, rather than when the worker completes the transaction, so
            # that a failing commit is retried and deadlettered like a failing handler.
            await transaction_context.commit()
        except Exception as e:
            if self.pdb_on_exception:
                pdb.post_mortem(sys.exc_info()[2])
                return
            self.logger.exception("retry.error", message=transport_message.message_label, message_id=message_id)
            # Before anything that can fail, as the message is then nacked too. It has no
            # effect if the message ends up deadlettered.
            transaction_context.before_nack(partial(self._wait_before_retry, context))
            await self.error_tracker.register_error(message_id, e)
            context.save_keys(RETRY_ATTEMPTS_KEY, len(await self.error_tracker.get_exceptions(message_id)))

            if self.fail_fast_checker.should_fail_fast(message_id, e):
                self.logger.exception("retry.fail_fast", message=transport_message.message_label, message_id=message_id)
                await self.error_tracker.mark_as_final(message_id)

            if await self.error_tracker.has_failed_too_many_times(message_id):
                self.logger.exception(
                    "retry.deadletter", message=transport_message.message_label, message_id=message_id
                )
                await self._handle_poisonous_message(transport_message, message_id)
                transaction_context.set_result(commit=False, ack=True)
            else:
                transaction_context.set_result(commit=False, ack=False)
            return

        transaction_context.set_result(commit=True, ack=True)
        try:
            await self.error_tracker.clean_up(message_id)
        except Exception:
            # The message is already committed, so it must still be acked.
            self.logger.exception(
                "retry.clean_up.error", message=transport_message.message_label, message_id=message_id
            )

    async def _wait_before_retry(self, context: IncomingStepContext, _: TransactionContext) -> None:
        attempts = context.load_keys(RETRY_ATTEMPTS_KEY) or 1
        # The exponent is capped as deadlettering may keep failing.
        delay = min(self.retry_delay * 2 ** min(attempts - 1, 30), self.max_retry_delay)
        if delay <= 0:
            return
        stopping: Event | None = context.load_keys(WORKER_STOPPING_KEY)
        with move_on_after(delay):
            await (stopping.wait() if stopping is not None else sleep_forever())

    async def _handle_poisonous_message(
        self,
        transport_message: TransportMessage,
        message_id: Any,
    ) -> None:
        exceptions = await self.error_tracker.get_exceptions(message_id)
        if len(exceptions) == 1:
            exception = exceptions[0]
        elif len(exceptions) > 1:
            exception = Exception("--".join(str(e) for e in exceptions))
        else:
            exception = Exception("Message failed too many times")
        message = deepcopy(transport_message)
        await self._pass_to_deadletter_queue(message, exception)
        await self.error_tracker.clean_up(message_id)

    async def _pass_to_deadletter_queue(self, transport_message: TransportMessage, exception: Exception) -> None:
        async with TransactionScope() as scope:
            await self.error_handler.handle_poison_message(transport_message, scope.transaction_context, exception)
            await scope.complete()

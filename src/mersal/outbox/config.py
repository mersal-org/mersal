from dataclasses import dataclass

from mersal.outbox.outbox_storage import OutboxStorage

__all__ = ("OutboxConfig",)


@dataclass
class OutboxConfig:
    """Configuration for the outbox feature."""

    storage: OutboxStorage
    "Sets the Outbox storage."
    forward: bool = True
    """Send the messages stored in the outbox, this app's and any other's sharing the storage.

    When several apps share a storage, one that forwards is enough: set this to False in
    the others so they don't all check it. They still store their messages. Nothing is
    sent unless a running app forwards.
    """
    forwarding_period: float = 1
    """Seconds between checks for stored messages (only with `forward`)."""

"""Feed interface."""

from __future__ import annotations

from typing import Iterator, Protocol, runtime_checkable

from bot.models import BookSnapshot


class FeedError(RuntimeError):
    """Raised when a Level 2 source cannot be opened or is misconfigured."""


@runtime_checkable
class BookFeed(Protocol):
    """A source of order-book snapshots.

    ``stream()`` blocks and yields snapshots until the feed ends or the process is
    interrupted. Implementations own their own threading / pacing.
    """

    def stream(self) -> Iterator[BookSnapshot]: ...

    def close(self) -> None: ...

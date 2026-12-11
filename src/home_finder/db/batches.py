"""Bound SQLite IN clauses independently of the caller's batch size."""

from collections.abc import Iterable, Iterator
from itertools import islice


def id_batches(ids: Iterable[str]) -> Iterator[tuple[str, list[str]]]:
    """Yield SQL placeholders and their bound values, below SQLite's old 999 limit."""
    remaining = iter(ids)
    while batch := list(islice(remaining, 500)):
        yield ",".join("?" * len(batch)), batch

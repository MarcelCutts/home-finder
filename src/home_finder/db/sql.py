"""Shared SQLite expressions and bound parameter groups."""

from collections.abc import Iterable, Iterator
from itertools import islice

# The properties table is aliased as p. A search result can have only
# the outcode until detail enrichment adds the rest of the postcode.
PROPERTY_OUTCODE_SQL = "UPPER(SUBSTR(TRIM(p.postcode), 1, INSTR(TRIM(p.postcode) || ' ', ' ') - 1))"


def id_batches(ids: Iterable[str]) -> Iterator[tuple[str, list[str]]]:
    """Yield SQL placeholders and their bound values, below SQLite's old 999 limit."""
    remaining = iter(ids)
    while batch := list(islice(remaining, 500)):
        yield ",".join("?" * len(batch)), batch

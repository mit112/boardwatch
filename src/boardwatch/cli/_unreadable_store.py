"""Say that a store is busy or damaged, the same way in every command that checks its schema.

`db_revision` raises when the store cannot be read (a lock held past the busy timeout, a corrupt
file). These commands already refuse an absent or older store in words, and a busy store is
neither, so it gets a refusal of its own rather than a traceback.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

import typer
from sqlalchemy.exc import DBAPIError


@contextmanager
def refuse_unreadable_store(say: Callable[[str], None]) -> Iterator[None]:
    """Turn a database error in the block into one line through `say` and exit code 1."""
    try:
        yield
    except DBAPIError as exc:
        # `orig` is SQLite's own message; `str(exc)` adds the SQL and a documentation link.
        say(f"the store cannot be read right now: {exc.orig}")
        raise typer.Exit(code=1) from None

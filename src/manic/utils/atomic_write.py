from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def atomic_write(target: str | Path) -> Iterator[Path]:
    """A path beside ``target`` to write; it replaces ``target`` only when the block succeeds.

    A failure, a cancel or a crash leaves the file that was there before.
    """
    target = Path(target).resolve()  # a link keeps pointing at its file
    partial = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        yield partial
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4


@contextmanager
def atomic_write(target: str | Path) -> Iterator[Path]:
    """A path beside ``target`` to write; it replaces ``target`` only when the block succeeds.

    A failure, a cancel or a crash leaves the file that was there before.
    """
    target = Path(target).resolve()  # a link keeps pointing at its file
    partial = target.with_name(f".{target.name}.{uuid4().hex[:8]}.tmp")
    partial.touch()  # a folder that cannot be written fails now, not after the work
    try:
        yield partial
        os.replace(partial, target)
    except BaseException:
        with suppress(OSError):  # still open on Windows: keep the error that matters
            partial.unlink(missing_ok=True)
        raise

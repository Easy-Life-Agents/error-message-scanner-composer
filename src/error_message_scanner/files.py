"""Opens files that somebody else may have put there to stop or fill the scan."""

from __future__ import annotations

import errno
import os
import re
import stat
from pathlib import Path
from typing import BinaryIO

# What a shell hands over for `--baseline <(git show main:errors.json)`.
HANDED_OVER = re.compile(r"/dev/(stdin|fd/\d+)|/proc/self/fd/\d+")


def _open(path: str | Path, links: bool) -> BinaryIO:
    # Without O_NONBLOCK, opening a pipe waits until something writes to it.
    how = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    opened = os.fdopen(os.open(path, how if links else how | getattr(os, "O_NOFOLLOW", 0)), "rb")
    if not stat.S_ISREG(os.fstat(opened.fileno()).st_mode):
        opened.close()
        raise OSError(errno.EINVAL, "it is not an ordinary file")
    return opened


def read_file(path: str | Path, most: int, links: bool = True) -> bytes:
    """The content of an ordinary file. A pipe or a device could be read forever, so those are refused."""
    if HANDED_OVER.fullmatch(str(path)):
        with open(path, "rb") as opened:
            return _read(opened, most)
    with _open(path, links) as opened:
        if os.fstat(opened.fileno()).st_size > most:
            raise OSError(errno.EFBIG, f"it is larger than {most:,} bytes")
        return _read(opened, most)


def first_bytes(path: Path, links: bool = True) -> bytes:
    """The start of an ordinary file, enough to tell what it is."""
    with _open(path, links) as opened:
        return opened.read(200)


def itself(path: Path) -> Path:
    """The file a link leads to."""
    return path if HANDED_OVER.fullmatch(str(path)) else path.resolve()


def _read(opened: BinaryIO, most: int) -> bytes:
    # Some files, such as those in /proc, are longer than they say.
    content = opened.read(most + 1)
    if len(content) > most:
        raise OSError(errno.EFBIG, f"it is larger than {most:,} bytes")
    return content


def shown_name(path: str | Path) -> str:
    """A path as text that any program can read, also when its bytes are not UTF-8."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")

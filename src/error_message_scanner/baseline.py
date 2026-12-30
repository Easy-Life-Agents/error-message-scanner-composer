"""Records today's findings so that later runs show only new ones."""

from __future__ import annotations

import errno
import json
import os
import tempfile
from pathlib import Path

from .files import read_file
from .model import Finding
from .output import clean

VERSION = 1
# Reading JSON takes many times its size in memory.
MAX_BYTES = 25_000_000


class BaselineError(Exception):
    """The baseline file cannot be used. The message is for the person running the scan."""


def _linked_folder(path: Path, scanned: Path) -> Path | None:
    """A folder on the way from the scanned folder to `path` that is a link, and so may lead anywhere."""
    file, top = Path(os.path.abspath(path)), Path(os.path.abspath(scanned))
    if not file.is_relative_to(top):
        return None
    inside = list(file.relative_to(top).parents)[:-1]
    return next((folder for folder in reversed(inside) if (top / folder).is_symlink()), None)


def write(path: Path, findings: list[Finding], scanned: Path | None = None) -> None:
    """Records the findings in `path`. A link in the folder `scanned` is never followed to it."""
    entries = [
        {"fingerprint": f.fingerprint, "rule": f.rule, "path": f.path, "function": f.function}
        for f in sorted(findings, key=lambda f: (f.path, f.line, f.rule))
    ]
    text = json.dumps({"version": VERSION, "findings": entries}, indent=1) + "\n"
    shown = clean(str(path))
    if path.is_symlink():
        # A link in the code being scanned could point at any file of the person running this.
        raise BaselineError(f"{shown} is a link, so nothing was written. Give the path of the file itself.")
    if scanned is not None and (linked := _linked_folder(path, scanned)):
        raise BaselineError(
            f"{clean(str(linked))} in the scanned folder is a link, so nothing was written. "
            "Give the path of the real folder."
        )
    if len(text) > MAX_BYTES:
        raise BaselineError(
            f"{len(findings):,} findings are too many for one baseline, so nothing was written. "
            "Scan the folders one by one, each with its own baseline."
        )
    try:
        _replace(path, text)
    except OSError as error:
        raise BaselineError(f"Could not write the baseline {shown}: {error.strerror}.") from error


def _replace(path: Path, text: str) -> None:
    """Writes beside the old file and then takes its place, so it is never left half written."""
    there = path.exists()
    if there and not path.is_file():
        raise OSError(errno.EINVAL, "it is not an ordinary file")
    if there and not os.access(path, os.W_OK):
        raise OSError(errno.EACCES, os.strerror(errno.EACCES))
    try:
        descriptor, beside = tempfile.mkstemp(prefix=".baseline-", dir=path.parent)
    except OSError:
        if not there:
            raise
        # The file may be written and its folder may not.
        _write_in_place(path, text)
        return
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as opened:
            opened.write(text)
        # A new file gets the rights any other would, and not the private ones of a temporary file.
        mask = os.umask(0)
        os.umask(mask)
        os.chmod(beside, path.stat().st_mode & 0o777 if there else 0o666 & ~mask)
        os.replace(beside, path)
    except BaseException as error:
        os.unlink(beside)
        # A file mounted into a container cannot be replaced, only written.
        if not (there and isinstance(error, OSError) and error.errno in (errno.EBUSY, errno.EXDEV, errno.EPERM)):
            raise
        _write_in_place(path, text)


def _write_in_place(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "w", encoding="utf-8") as opened:
        opened.write(text)


def read(path: Path) -> set[str]:
    shown = clean(str(path))
    try:
        data = json.loads(read_file(path, MAX_BYTES))
        if data["version"] != VERSION:
            version = clean(str(data["version"]), 40)
            raise BaselineError(f"The baseline {shown} has version {version}. Write it again.")
        return {entry["fingerprint"] for entry in data["findings"]}
    except OSError as error:
        raise BaselineError(f"Could not read the baseline {shown}: {error.strerror}.") from error
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        raise BaselineError(f"{shown} is not a baseline file. Write it again with --write-baseline.") from error

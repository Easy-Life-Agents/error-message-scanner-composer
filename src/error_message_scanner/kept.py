"""Keeps what was found in each file, so that the next scan only takes files apart that are new or changed."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, fields
from functools import cache
from pathlib import Path

from .files import read_file

# The folder made inside the one that was given. Nothing outside it is ever changed.
FOLDER = "error-message-scanner"
NAME = re.compile(r"[0-9a-f]{64}\.json|\.new-\w+")
# What was not used for this long is thrown away.
DAYS = 30
DAY = 86_400
MAX_SIZE = 50_000_000


class KeptError(Exception):
    """The folder cannot be used."""


@cache
def _names_of(kind: type) -> tuple[str, ...]:
    return tuple(field.name for field in fields(kind))


def _written(one: object) -> object:
    """A value as JSON can hold it. Whatever is not plain is a list that begins with what it is."""
    if one is None or isinstance(one, str | int | float):
        return one
    if isinstance(one, list | tuple | set):
        return [type(one).__name__, *map(_written, one)]
    if isinstance(one, dict):
        return [type(one).__name__, *([_written(key), _written(value)] for key, value in one.items())]
    return [type(one).__name__, *(_written(getattr(one, name)) for name in _names_of(type(one)))]


GROUPS = {"list": list, "tuple": tuple, "set": set}
PAIRS = {"dict": dict, "Counter": Counter}


def _read(one: object, kinds: dict[str, type]) -> object:
    if not isinstance(one, list):
        return one
    kind, *rest = one
    if kind in GROUPS:
        return GROUPS[kind](_read(part, kinds) for part in rest)
    if kind in PAIRS:
        return PAIRS[kind]({_read(key, kinds): _read(value, kinds) for key, value in rest})
    return kinds[kind](*(_read(part, kinds) for part in rest))


def _this_scanner() -> str:
    """Changes with every change of the scanner, its rules and its parsers."""
    here = Path(__file__).parent
    found = hashlib.sha256(sys.version.encode())
    for file in sorted([*here.rglob("*.py"), *here.rglob("*.json")]):
        found.update(file.read_bytes())
    for name, module in sorted(sys.modules.items()):
        place = getattr(module, "__file__", None)
        if name.startswith("tree_sitter") and place and not place.endswith(".py"):
            # Not its time, which is another one after each install.
            found.update(Path(place).read_bytes())
    return found.hexdigest()


@dataclass(frozen=True)
class Kept:
    """The results kept in a folder. It is handed to the processes that read the files."""

    folder: str
    scanner: str

    @classmethod
    def open(cls, given: Path, scanned: Path) -> Kept:
        """Makes the folder ready. It holds pieces of the code, so nobody else may read it or write in it.

        What is kept decides what a report says, so it cannot be a part of the
        code that is scanned, whose author could have written it.
        """
        folder = given / FOLDER
        try:
            real = given.resolve()
        except (OSError, RuntimeError) as error:
            raise KeptError(f"The folder {given} of --cache cannot be used: {error}. Give another one.") from error
        try:
            home = Path.home().resolve()
        except (OSError, RuntimeError):
            home = None
        for whole in (scanned, *scanned.parents):
            # Some keep their whole home folder in Git. That is their own, and not from who wrote the code.
            theirs = whole == scanned or (whole != home and (whole / ".git").exists())
            if theirs and real.is_relative_to(whole):
                raise KeptError(
                    f"The folder of --cache is inside {whole}, so the code that is scanned could bring its own "
                    "results. Give a folder outside it, such as ~/.cache/error-message-scanner."
                )
        try:
            real.mkdir(mode=0o700, exist_ok=True)
            # The real path, as a file is only read when it is where its path says.
            folder = real / FOLDER
            folder.mkdir(mode=0o700, exist_ok=True)
            there = os.lstat(folder)
            if not stat.S_ISDIR(there.st_mode):
                raise KeptError(f"{folder} is a link or a file. Give another folder with --cache.")
            if hasattr(os, "getuid") and (there.st_uid != os.getuid() or there.st_mode & 0o022):
                raise KeptError(
                    f"Somebody else could change what is in {folder}, so it is not used. Give a folder of your own "
                    "with --cache."
                )
        except OSError as error:
            raise KeptError(f"The folder {folder} of --cache cannot be used: {error.strerror}.") from error
        return cls(str(folder), _this_scanner())

    def _file(self, about: tuple, source: bytes) -> str:
        name = hashlib.sha256(json.dumps([self.scanner, *about]).encode() + b"\n" + source).hexdigest()
        return os.path.join(self.folder, name[:2], f"{name}.json")

    def get(self, about: tuple, source: bytes, kinds: dict[str, type]) -> object | None:
        """What was kept for this file with this content, or None."""
        file = self._file(about, source)
        try:
            found = _read(json.loads(read_file(file, MAX_SIZE, links=False)), kinds)
            if time.time() - os.stat(file).st_mtime > DAY:
                os.utime(file)
        except FileNotFoundError:  # error-scan: ok it was not read before
            return None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):  # error-scan: ok the file is read afresh
            return None
        return found

    def put(self, about: tuple, source: bytes, found: object) -> str:
        """Keeps a result. Gives the reason when that did not work, which is no reason to stop the scan."""
        file = self._file(about, source)
        beside = ""
        try:
            text = json.dumps(_written(found), separators=(",", ":"))
            if len(text) > MAX_SIZE:
                return ""
            os.makedirs(os.path.dirname(file), mode=0o700, exist_ok=True)
            # It is moved into its place when it is whole, as another scan can run at the same time.
            descriptor, beside = tempfile.mkstemp(prefix=".new-", dir=os.path.dirname(file))
            with os.fdopen(descriptor, "w", encoding="utf-8", errors="surrogatepass") as opened:
                opened.write(text)
            os.replace(beside, file)
        except OSError as error:
            if beside and os.path.exists(beside):
                os.unlink(beside)
            return error.strerror or type(error).__name__
        return ""

    def clear_old(self) -> None:
        """Throws away what was not used for a month. Only files that this class wrote are touched."""
        oldest = time.time() - DAYS * DAY
        for file in Path(self.folder).glob("??/*"):
            try:
                if NAME.fullmatch(file.name) and file.lstat().st_mtime < oldest:
                    file.unlink()
            except OSError:  # error-scan: ok another scan was first, or it stays until the next time
                continue

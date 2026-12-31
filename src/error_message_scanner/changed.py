"""Tells which files are not as they were at a Git commit.

Git itself only lists what the commit holds. `git diff` would run programs that
the settings of the scanned repository name, and nothing of the scanned code is
ever run.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .files import read_file, shown_name

MOST_SECONDS = 120
# These say which repository Git works on, and are set while one of its hooks runs.
OF_A_HOOK = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR", "GIT_NAMESPACE",
}
ENTRY = re.compile(rb"\d+ (blob|commit) ([0-9a-f]+)\t(.+)", re.DOTALL)
# Repositories inside this one that are looked into.
MOST_INSIDE = 500
# What Git may list, in bytes. A hundred thousand files take ten million.
MOST_LISTED = 50_000_000


class ChangedError(Exception):
    """The files of a commit could not be listed."""


def _program() -> str | None:
    """Git, from the folders of the PATH alone. Windows would look in the current folder first."""
    name = "git.exe" if os.name == "nt" else "git"
    for folder in os.environ.get("PATH", os.defpath).split(os.pathsep):
        program = os.path.join(folder, name)
        if os.path.isabs(folder) and os.path.isfile(program) and os.access(program, os.X_OK):
            return program
    return None


@dataclass
class _Lister:
    """Runs Git for one scan, within the time and the room that the scan has."""

    until: float
    room: int = MOST_LISTED
    # The folders looked into, as one repository can name itself as a part of it.
    seen: set[Path] = field(default_factory=set)

    def git(self, folder: Path, *arguments: str) -> bytes:
        program = _program()
        if program is None:
            raise ChangedError("--changed-since needs the program git, which is not installed or not in the PATH.")
        if Path(program).resolve().is_relative_to(folder):
            raise ChangedError("The program git that would be run is in the scanned folder, so it was not run.")
        settings = {name: value for name, value in os.environ.items() if name not in OF_A_HOOK}
        # A commit that is not here whole is not fetched, as that can run programs too.
        settings |= {
            "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
        }
        command = [program, "--no-pager", "-c", "core.fsmonitor=false", "-C", str(folder), *arguments]
        with tempfile.TemporaryFile() as said:
            try:
                started = subprocess.Popen(  # noqa: S603 - Git, with the arguments given here and no shell
                    command, env=settings, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=said,
                )
            except OSError as error:
                raise ChangedError(
                    f"Git could not be started to list the files of the commit: {error.strerror}. Check that git runs."
                ) from error
            listed = self._read(started, folder)
            said.seek(0)
            why = said.read(2000).decode("utf-8", "replace").strip().removeprefix("fatal: ")
        if started.returncode:
            raise ChangedError(
                f"Git could not list the files of the commit in {folder}: {why or f'code {started.returncode}'}. "
                "Try git fsck there."
            )
        return listed

    def _read(self, started: subprocess.Popen, folder: Path) -> bytes:
        """What Git lists. A small repository can be made to list files without end."""
        late = threading.Event()

        def stop() -> None:
            late.set()
            started.kill()

        clock = threading.Timer(max(0.0, self.until - time.monotonic()), stop)
        clock.start()
        parts: list[bytes] = []
        try:
            while part := started.stdout.read(65_536):
                parts.append(part)
                self.room -= len(part)
                if self.room < 0:
                    raise ChangedError(f"The commit names too many files in {folder} to compare them all.")
        finally:
            if self.room < 0:
                started.kill()
            started.stdout.close()
            started.wait()
            clock.cancel()
            # The files are read by other processes, which cannot be started safely beside a thread.
            clock.join()
        if late.is_set():
            raise ChangedError(f"Git took too long to list the files of the commit in {folder}. Try a smaller folder.")
        return b"".join(parts)

    def files(self, folder: Path, commit: str, above: str = "") -> dict[str, str]:
        files: dict[str, str] = {}
        self.seen.add(folder)
        for entry in self.git(folder, "ls-tree", "-r", "-z", commit).split(b"\0"):
            found = ENTRY.fullmatch(entry)
            if found is None:
                continue
            kind, name, path = found[1], found[2].decode(), os.fsdecode(found[3])
            if kind == b"blob":
                files[shown_name(above + path)] = name
                continue
            # A repository inside this one has files of its own, when it was fetched. No link is followed to it.
            inside = folder / path
            if {".", ".."} & set(path.split("/")) or inside in self.seen or len(self.seen) >= MOST_INSIDE:
                continue
            if inside.resolve() == inside and (inside / ".git").exists():
                files |= self.files(inside, name, f"{above}{path}/")
        return files


def files_at(folder: Path, commit: str, until: float | None = None) -> dict[str, str]:
    """The files of the folder at a commit, by their path as a report shows it, each with the name of its content.

    `folder` is a real path, and `until` the moment the scan has to end.
    """
    if not commit or commit.startswith("-"):
        raise ChangedError(f"--changed-since needs a commit, a branch or a tag, and not {commit!r}.")
    latest = time.monotonic() + MOST_SECONDS
    lister = _Lister(latest if until is None else min(until, latest))
    try:
        inside = lister.git(folder, "rev-parse", "--is-inside-work-tree").strip()
    except ChangedError as error:
        raise ChangedError(f"--changed-since needs a folder that Git keeps track of. {error}") from error
    if inside != b"true":
        raise ChangedError("--changed-since needs a folder that Git keeps track of.")
    try:
        name = lister.git(folder, "rev-parse", "--verify", "--end-of-options", commit + "^{commit}").decode().strip()
    except ChangedError as error:
        raise ChangedError(
            f"There is no commit, branch or tag called {commit!r} here. A build server often fetches only the last "
            "commit, and then has to be told to fetch the others."
        ) from error
    return lister.files(folder, name)


def is_changed(full: str, name: str | None, most: int) -> bool:
    """Whether a file has another content than the one Git gave this name. One that cannot be read counts as changed."""
    if name is None:
        return True
    try:
        content = read_file(full, most, links=False)
    except OSError:  # error-scan: ok the scan reads it as well and says why it could not
        return True
    # Git can write other line ends into the folder than it keeps.
    return all(_name_of(text, name) != name for text in (content, content.replace(b"\r\n", b"\n")))


def _name_of(content: bytes, like: str) -> str:
    # Git's own way to name a content. It protects nothing here.
    made = hashlib.sha256() if len(like) == 64 else hashlib.sha1(usedforsecurity=False)
    made.update(b"blob %d\0" % len(content) + content)
    return made.hexdigest()

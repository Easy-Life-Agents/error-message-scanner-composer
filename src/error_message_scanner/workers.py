"""Does each piece of work in a process of its own, which can be lost without losing the rest.

A parser is a C program. A file written to do so can crash it, or keep it busy
where Python has no say, and only ending the process stops that.
"""

from __future__ import annotations

import ctypes
import heapq
import multiprocessing
import os
import pickle
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from multiprocessing.connection import Connection, wait
from typing import Any

try:
    import resource
except ImportError:  # error-scan: ok only Unix has it, and the memory limit is left out elsewhere
    resource = None

TOGETHER = 16
# Shared by all the workers, on top of what each one starts with.
MAX_MEMORY = 4_000_000_000
# A real file near the size limit takes about 200 MB, so with many workers each still gets this much.
LEAST_MEMORY = 500_000_000
# The system cannot wait for longer than some 24 days in one go.
LONGEST_WAIT = 86_400
# Answers waiting for an earlier one, in bytes. Past this the workers wait too.
MAX_WAITING = 50_000_000
TOO_SLOW = "too slow"
LOST = "lost"
NOT_REACHED = "not reached"
PR_SET_PDEATHSIG = 1
SAFE_PATH = "PYTHONSAFEPATH"
_safe_path_lock = threading.Lock()
_safe_path_users = 0
_safe_path_before: str | None = None


@contextmanager
def only_installed_code() -> Iterator[None]:
    """Keeps the folder being scanned off the import path of the processes started here.

    Where they are not copies of this one, they start with `python -c`, which
    would run a `multiprocessing` folder found there.
    """
    global _safe_path_users, _safe_path_before
    with _safe_path_lock:
        if not _safe_path_users:
            _safe_path_before = os.environ.get(SAFE_PATH)
            os.environ[SAFE_PATH] = "1"
        _safe_path_users += 1
    try:
        yield
    finally:
        with _safe_path_lock:
            _safe_path_users -= 1
            if not _safe_path_users:
                os.environ.pop(SAFE_PATH, None)
                if _safe_path_before is not None:
                    os.environ[SAFE_PATH] = _safe_path_before


@dataclass
class _Worker:
    process: Any
    pipe: Connection
    ready: bool = False
    # The places in the list of jobs that it was given and has not answered yet.
    doing: deque[int] = field(default_factory=deque)


def _limit(kind: int, most: int) -> None:
    hard = resource.getrlimit(kind)[1]
    resource.setrlimit(kind, (most if hard == resource.RLIM_INFINITY else min(most, hard), hard))


def _in_use() -> int:
    """The memory this process has already, which for a copy of a large program is a lot."""
    try:
        with open("/proc/self/statm", "rb") as opened:
            return int(opened.read().split()[0]) * resource.getpagesize()
    except (OSError, ValueError, IndexError):  # error-scan: ok without /proc the limit is only a little lower
        return 0


def end_with_parent(sign: int) -> bool:
    """Asks Linux to send this process `sign` when the one that started it ends, however that happens."""
    if sys.platform != "linux":
        return False
    before = os.getppid()
    try:
        asked = ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, sign, 0, 0, 0) == 0
    except (OSError, AttributeError):  # error-scan: ok the caller is told
        return False
    if asked and os.getppid() != before:
        # It ended just before this was asked.
        os.kill(os.getpid(), sign)
    return asked


def _watch_parent() -> None:
    """Ends this process when the scan has ended, on systems that cannot do it themselves."""
    parent = multiprocessing.parent_process()
    if parent is not None:
        wait([parent.sentinel])
        os._exit(2)


def _work(pipe: Connection, others: list[Connection], do: Callable, seconds: float, memory: int) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) is not signal.SIG_IGN:
            # What the scan does on these signals is not for its workers.
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    if not (hasattr(signal, "SIGKILL") and end_with_parent(signal.SIGKILL)):
        threading.Thread(target=_watch_parent, daemon=True).start()
    for other in others:
        # A copy of this end would keep the other workers waiting after the scan itself was ended.
        other.close()
    timed = hasattr(signal, "setitimer")
    if timed:
        # Left to the system, this signal ends the process, also inside a parser.
        signal.signal(signal.SIGPROF, signal.SIG_DFL)
    if resource is not None:
        _limit(resource.RLIMIT_CORE, 0)
        if sys.platform == "linux":
            _limit(resource.RLIMIT_AS, _in_use() + memory)
    pipe.send(None)
    while True:
        try:
            jobs = pipe.recv()
        except (EOFError, MemoryError):  # error-scan: ok the scan has ended, or it names the file lost here
            return
        for job in jobs:
            if timed:
                signal.setitimer(signal.ITIMER_PROF, seconds)
            done = do(job)
            if timed:
                signal.setitimer(signal.ITIMER_PROF, 0)
            try:
                pipe.send(done)
            except (OSError, MemoryError):  # error-scan: ok the scan has ended, or it names the file lost here
                return


def _context() -> Any:
    # A copy of this process starts at once, and is only safe to make while nothing else runs in it.
    if sys.platform != "linux":
        return multiprocessing.get_context()
    # Before Python 3.14 the usual way here is a copy as well, so the other one is asked for by name.
    return multiprocessing.get_context("fork" if threading.active_count() == 1 else "forkserver")


def _unpack(size: int, answer: Any) -> Any:
    """An answer as the worker gave it. A worker runs the same code with the same rights as this process."""
    return pickle.loads(answer) if size else answer  # noqa: S301 - from our own worker, never from a file


def _can_start_safely(copies: bool) -> bool:
    """False when `-E` makes a new Python pass over the setting that `only_installed_code` makes."""
    return copies or not sys.flags.ignore_environment or sys.flags.safe_path


def run(
    do: Callable, jobs: list, count: int, seconds: float, lost: Callable[[Any, str], Any],
    here: Callable | None = None, until: float | None = None,
) -> Iterator[Any]:
    """Gives `do(job)` for each job, in order. A job that ends its process gives `lost(job, why)`.

    When no process can be started, `here(job)` does the work in this one, and
    has to keep the time limit itself. `until` is the moment, as given by
    `time.monotonic`, after which the jobs left are `lost` as not reached.
    """
    context = _context()
    copies = context.get_start_method() == "fork"
    # The places in the list of jobs that nobody has yet. The lowest is always the first of this heap.
    waiting = list(range(len(jobs)))
    # The answers whose turn has not come, each with its size. One not yet unpacked is still in bytes.
    done: dict[int, tuple[int, Any]] = {}
    workers: list[_Worker] = []
    held = 0
    following = 0
    # False when a process that starts ends before it can work, which the next one would do too.
    works = _can_start_safely(copies)

    def start() -> bool:
        mine, theirs = context.Pipe()
        others = [mine, *(w.pipe for w in workers)] if copies else []
        memory = max(LEAST_MEMORY, MAX_MEMORY // max(1, min(count, len(jobs))))
        process = context.Process(target=_work, args=(theirs, others, do, seconds, memory), daemon=True)
        try:
            process.start()
        except OSError:  # error-scan: ok it is tried again, and the work is done here when none can start
            mine.close()
            return False
        finally:
            theirs.close()
        workers.append(_Worker(process, mine))
        return True

    def hand_out(worker: _Worker) -> None:
        if worker.ready and not worker.doing and waiting:
            worker.doing.extend(heapq.heappop(waiting) for _ in range(min(TOGETHER, len(waiting))))
            try:
                worker.pipe.send([jobs[place] for place in worker.doing])
            except OSError:  # error-scan: ok it has ended, which is noticed when its answer is read
                return

    def give_up(worker: _Worker) -> None:
        """Names the job a process ended on, and leaves the others it had to the next one."""
        nonlocal works
        worker.process.join()
        workers.remove(worker)
        worker.pipe.close()
        if not worker.ready:
            works = False
        if worker.doing:
            slow = hasattr(signal, "SIGPROF") and worker.process.exitcode == -signal.SIGPROF
            place = worker.doing.popleft()
            done[place] = 0, lost(jobs[place], TOO_SLOW if slow else LOST)
            for left in worker.doing:
                heapq.heappush(waiting, left)

    def heard() -> list[Connection]:
        """The workers to listen to. When much is waiting, only those that the next answer depends on."""
        needed = [w for w in workers if not w.ready or (w.doing and w.doing[0] == following)]
        return [w.pipe for w in (needed if held > MAX_WAITING and needed else workers)]

    try:
        with only_installed_code():
            while following < len(jobs):
                left = None if until is None else until - time.monotonic()
                if left is not None and left <= 0:
                    break
                while works and len(workers) < min(count, len(waiting)) and start():
                    pass
                if workers:
                    for pipe in wait(heard(), None if left is None else min(left, LONGEST_WAIT)):
                        worker = next(w for w in workers if w.pipe is pipe)
                        try:
                            answer = pipe.recv_bytes()
                        except (EOFError, OSError):  # error-scan: ok give_up says which job it ended on
                            give_up(worker)
                            continue
                        if worker.ready:
                            done[worker.doing.popleft()] = len(answer), answer
                            held += len(answer)
                        worker.ready = True
                    # Also those that had nothing to do before another one gave its work back.
                    for worker in workers:
                        hand_out(worker)
                elif following not in done:
                    place = heapq.heappop(waiting)
                    done[place] = 0, (here or do)(jobs[place])
                while following in done:
                    size, answer = done.pop(following)
                    held -= size
                    following += 1
                    yield _unpack(size, answer)
        for place in range(following, len(jobs)):
            size, answer = done.pop(place, (0, None))
            if answer is None:
                answer = lost(jobs[place], NOT_REACHED)
            yield _unpack(size, answer)
    finally:
        for worker in workers:
            worker.process.kill()
            worker.process.join()
            worker.pipe.close()

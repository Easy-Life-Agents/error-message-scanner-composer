"""The way a message takes: from the call that writes its text, through the functions it is handed on by."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field

from .linked import Key, Step
from .model import Finding, MessageEntry

# Functions looked at for one message. A real one is handed on by a few.
MAX_LOOKED_AT = 1000
# What the ways of a whole scan may add to a report, in characters.
MAX_IN_ALL = 20_000_000
STEP_SIZE = 80
# What is kept of the code of a step.
MAX_SOURCE = 200


@dataclass
class Ways:
    """What each function does with the text it is given."""

    steps: dict[Key, list[Step]] = field(default_factory=dict)
    by_file: dict[str, list[Key]] = field(default_factory=dict)
    size: int = 0
    # True when there was no room or no time for one of them.
    full: bool = False
    _found: dict[tuple[Key, str], tuple[list[Step], int]] = field(default_factory=dict)

    def put(self, path: str, steps: dict[tuple[str, str, int | None], list[Step]]) -> None:
        """Notes what the functions of a file do, in place of what was known before it was read again."""
        self._found.clear()
        for key in self.by_file.pop(path, ()):
            self.steps.pop(key, None)
        self.by_file[path] = [(path, *key) for key in steps]
        self.steps.update(((path, *key), found) for key, found in steps.items())

    def of(self, key: Key, goes_to: str) -> tuple[list[Step], int]:
        """The shortest way from a function to a place that reports the text, and how many other places do.

        One that reports it to `goes_to` comes before the others.
        """
        if (key, goes_to) not in self._found:
            self._found[key, goes_to] = self._look(key, goes_to)
        return self._found[key, goes_to]

    def _look(self, key: Key, goes_to: str) -> tuple[list[Step], int]:
        # Each function with the one before it and the step that led here.
        came: dict[Key, tuple[Key, Step] | None] = {key: None}
        waiting = deque([key])
        first: tuple[Key, Step] | None = None
        ends: set[tuple[str, int, str]] = set()
        while waiting and len(came) < MAX_LOOKED_AT:
            here = waiting.popleft()
            for step in self.steps.get(here, ()):
                if step.leads_to is None:
                    if first is None or (step.goes_to == goes_to != first[1].goes_to):
                        first = here, step
                    ends.add((step.path, step.line, step.source))
                elif step.leads_to not in came:
                    came[step.leads_to] = here, step
                    waiting.append(step.leads_to)
        return (self._back(*first, came), len(ends) - 1) if first is not None else ([], 0)

    @staticmethod
    def _back(here: Key, last: Step, came: dict[Key, tuple[Key, Step] | None]) -> list[Step]:
        way, before = [last], came[here]
        while before is not None:
            here, step = before
            way.append(step)
            before = came[here]
        return way[::-1]

    def fill(self, records: Iterable[Finding | MessageEntry], until: float | None = None) -> None:
        """Says of each record that is handed on where its text goes from there."""
        for one in records:
            if one.leads_to is None:
                continue
            if until is not None and time.monotonic() >= until:
                self.full = True
                return
            way, others = self.of(one.leads_to, one.goes_to)
            if not way:
                continue
            begin = [Step(one.path, one.line, one.function, " ".join(one.source.split())[:MAX_SOURCE])]
            if one.written_line:
                begin.insert(0, Step(one.written_path, one.written_line, "", ""))
            whole = begin + way
            self.size += sum(STEP_SIZE + len(s.path) + len(s.function) + len(s.source) for s in whole)
            if self.size > MAX_IN_ALL:
                self.full = True
                return
            one.passed_through, one.other_ends = whole, others


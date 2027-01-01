"""Loads the rule files that name the calls which report errors."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .linked import Known
    from .search import Search


class ArgumentsAfter(Protocol):
    def after(self, position: int) -> str: ...


@dataclass(frozen=True)
class CallRule:
    """A call that reports an error.

    `message` is the position of the message argument and `keyword` its name.
    `receiver` is a pattern the object or class before the name must match; an
    empty string means the call must have none. `requires` is a pattern the
    remaining arguments must match: those after the message, so its own words
    never count. `text_only` leaves out a call given no text, such as an exit
    with a number. `listed` says whether the call is an error message at all.
    `needs_level` makes it one only when it is given a level of warning or above.
    `placeholders` counts names such as `%value` in the text as values.
    `in_catch` is for calls that show any kind of message, so it counts only where
    an error was caught. `name_is_enough` is for checks on a value, where the
    value's name alone says what is wrong. `exact` is for a call whose text is at
    that position and nowhere else.
    """

    names: frozenset[str]
    goes_to: str
    message: int | None = 0
    keyword: str | None = None
    receiver: re.Pattern | None = None
    no_receiver: bool = False
    requires: re.Pattern | None = None
    has_cause: bool = False
    scored: bool = True
    text_only: bool = False
    listed: bool = True
    needs_level: bool = False
    placeholders: bool = False
    in_catch: bool = False
    name_is_enough: bool = False
    exact: bool = False
    # True where another argument says what the error is about, as the name of a parameter does.
    names_item: bool = False

    def matches(self, receiver: str, name: str, arguments: ArgumentsAfter) -> bool:
        if name not in self.names:
            return False
        if self.no_receiver and receiver:
            return False
        if self.receiver is not None and not self.receiver.search(receiver):
            return False
        return self.requires is None or bool(self.requires.search(arguments.after(self.message or 0)))


@dataclass
class Rules:
    calls: list[CallRule] = field(default_factory=list)
    exceptions: list[CallRule] = field(default_factory=list)
    # Calls that return their text, with the position of that text.
    wrappers: dict[str, int] = field(default_factory=dict)
    # What the first pass found in the other files, and the path of the one being read.
    known: Known | None = None
    path: str = ""
    # What somebody looks for, and the functions whose calls are asked for.
    search: Search | None = None
    calls_to: frozenset[str] = frozenset()
    # Lines whose function and class are asked for, with the comments above those.
    told_at: frozenset[int] = frozenset()

    def find_call(self, receiver: str, name: str, arguments: ArgumentsAfter) -> CallRule | None:
        return next((r for r in self.calls if r.matches(receiver, name, arguments)), None)

    def find_exception(self, name: str) -> CallRule | None:
        return next((r for r in self.exceptions if name in r.names), None)


def _call_rule(entry: dict) -> CallRule:
    receiver = entry.get("receiver")
    requires = entry.get("requires")
    return CallRule(
        names=frozenset(entry["names"]),
        goes_to=entry["goes_to"],
        message=entry.get("message", 0),
        keyword=entry.get("keyword"),
        receiver=re.compile(receiver) if receiver else None,
        no_receiver=receiver == "",
        requires=re.compile(requires) if requires else None,
        has_cause=entry.get("has_cause", False),
        scored=entry.get("scored", True),
        text_only=entry.get("text_only", False),
        listed=entry.get("listed", entry.get("scored", True)),
        needs_level=entry.get("needs_level", False),
        placeholders=entry.get("placeholders", False),
        in_catch=entry.get("in_catch", False),
        name_is_enough=entry.get("name_is_enough", False),
        exact=entry.get("exact", False),
        names_item=entry.get("names_item", False),
    )


def load_rules(names: list[str]) -> Rules:
    """Merges the named packs. An earlier pack's rule wins over a later one's."""
    rules = Rules()
    for name in names:
        text = resources.files(__package__).joinpath("packs", f"{name}.json").read_text(encoding="utf-8")
        data = json.loads(text)
        rules.calls += [_call_rule(entry) for entry in data.get("calls", [])]
        rules.exceptions += [_call_rule(entry) for entry in data.get("exceptions", [])]
        rules.wrappers |= data.get("wrappers", {})
    return rules

"""What one file tells about the text of messages in another: functions that pass a text on, and constants."""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from collections.abc import Container, Iterator, Sequence
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import PurePosixPath

from .rules import CallRule

# Classes above each other that are looked through.
MAX_PARENTS = 20
# How many names of them are looked up. Those of a library are not found here.
MAX_TRIED = 200
# What one file may add to what is known about the whole scan, in names and in characters.
MAX_LINKS = 20_000
MAX_LINKED_IN_FILE = 2_000_000
# Files looked through for a name that one file brings in for another.
MAX_HANDED_ON = 20
# Files whose names one file may hand on as a whole. Real ones do so for some twenty.
MAX_STARS = 100
# The steps taken to see whether one file is worth reading again. Real files need a small part of it.
MAX_WORK = 400_000
# What a text takes beside its characters.
TEXT_SIZE = 200
# What stands behind the name of a function, where the texts it returns are kept beside those of constants.
CALLED = "()"
# What stands before the place of a function that is written inside another one.
INSIDE = "@"
# What joins the words of a namespace, in the languages where a file says its own.
SIGNS = {"namespace": "\\", "package": ".", "using": ".", "include": ".", "constant": "."}
# What stands behind a class when a name may as well belong to none, but to the namespace around it.
OR_OUTSIDE = "?"
CLASS_WORD = re.compile(r"[A-Z]\w*")
# A short name for the folder with the code, such as `@/lib/errors`.
ALIAS = re.compile(r"^(?:[@~#]/|\$(?=lib/))")
SCRIPT_END = re.compile(r"\.(?:[mc]?[jt]sx?|svelte|vue)$")


# The file, the class, the name and the number of parameters of a function.
Key = tuple[str, str, str, int | None]


@dataclass(frozen=True)
class Written:
    """A text and the place it is written, for one used somewhere else. An empty path is the same file."""

    text: str
    literal: str
    values: tuple[str, ...]
    line: int
    path: str = ""
    # True for one that is listed as a message where it is written.
    judged: bool = False
    # True where a comment beside it gives a reason.
    accepted: bool = False
    # True for one that a function gives back with values in it that may come from its caller.
    needs_caller: bool = False

    @property
    def size(self) -> int:
        return TEXT_SIZE + len(self.text) + len(self.literal) + sum(TEXT_SIZE + len(value) for value in self.values)


@dataclass(frozen=True)
class Step:
    """One place that a message passes through."""

    path: str
    line: int
    function: str
    source: str
    # The function it is handed to next, with its file. None where it is reported.
    leads_to: Key | None = None
    # Who gets it, where it is reported.
    goes_to: str = ""


class TooMuchWork(Exception):  # noqa: N818 - it ends the search and is no error
    """A file made to keep the search busy."""


@dataclass(frozen=True)
class PassedOn:
    """A function that hands one of its parameters on as a message. `owner` is its class."""

    owner: str
    name: str
    # Told apart by the number of parameters where a language allows two of one name.
    arity: int | None
    # Where the caller puts the text: its position, and its name.
    index: int | None
    keyword: str
    goes_to: str
    has_cause: bool
    # True when only one of the functions that may be meant hands it on.
    unsure: bool = False

    def rule(self) -> CallRule:
        return CallRule(
            names=frozenset(), goes_to=self.goes_to, message=self.index, keyword=self.keyword,
            has_cause=self.has_cause, exact=True,
        )


class Table:
    """The files that define each name."""

    def __init__(self) -> None:
        self._files: dict[str, dict[str, None]] = defaultdict(dict)
        # The same by the namespace or package they are in.
        self._within: dict[tuple[str, str], dict[str, None]] = defaultdict(dict)

    def add(self, name: str, module: str, path: str) -> None:
        self._files[name][path] = None
        self._within[module, name][path] = None

    def files(self, name: str) -> Container[str]:
        return self._files.get(name, ())

    def within(self, module: str, name: str) -> list[str]:
        return list(self._within.get((module, name), ()))


@dataclass
class Links:
    """What one file defines and uses. The `owner` in a key is a class or an object, or empty."""

    passed_on: set[PassedOn] = field(default_factory=set)
    # What those do with it, by their class, name and number of parameters.
    steps: dict[tuple[str, str, int | None], list[Step]] = field(default_factory=dict)
    functions: Counter[tuple[str, str, int | None]] = field(default_factory=Counter)
    # Each class with those it extends. None for a name used for two of them.
    classes: dict[str, tuple[str, ...] | None] = field(default_factory=dict)
    # Those of them that say that other files hold a part of them too.
    parts: set[str] = field(default_factory=set)
    # Those whose body is in this file, where a method can be written outside of it.
    whole: set[str] = field(default_factory=set)
    # The texts a constant or a property can hold, and whether those are all of them.
    texts: dict[tuple[str, str], tuple[tuple[Written, ...], bool]] = field(default_factory=dict)
    # Classes of errors that write their own text, with its line.
    errors: dict[str, int] = field(default_factory=dict)
    # Each name brought in, with the module it comes from and its name there.
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)
    # The namespace or package the file says it is in.
    module: str = ""
    # The namespace of each name that stands in another one than `module`, where a file has more than one.
    modules: dict[str, str] = field(default_factory=dict)
    # The modules whose names it all hands on, as in `export * from './errors'`.
    stars: list[str] = field(default_factory=list)
    # The functions called here, as the owner, the name and the number of arguments where that counts.
    calls: set[tuple[str, str, int | None]] = field(default_factory=set)
    # The names that hold a message here and are not known from this file, and the classes of errors raised.
    asked: set[tuple[str, str]] = field(default_factory=set)
    raised: set[str] = field(default_factory=set)
    size: int = 0

    def module_of(self, name: str) -> str:
        return self.modules.get(name, self.module)

    def has_room(self, *names: str) -> bool:
        """Counts one more record. False when there is no room for it."""
        length = sum(map(len, names))
        entries = sum(map(len, (self.functions, self.classes, self.texts, self.imports, self.calls, self.asked)))
        entries += len(self.stars) + len(self.modules)
        if entries >= MAX_LINKS or self.size + length > MAX_LINKED_IN_FILE:
            return False
        self.size += length + 50
        return True


class Known:
    """Everything the files of one family of languages define.

    A name is only followed to the place the code says it comes from. One from
    a library that was not scanned, or that two files define, ends the search.

    `finds_by` says how a file names another: by its `path` with dots, as a
    `module` where a single word is a library, by the `namespace` or the
    `package` written in it, by the `folder` it is in, or by those it says are in
    `using`. In Ruby a `constant` is looked for in the modules around the code, and
    a class can be opened again in any file. In C++ that is `include`, as only there a function or a constant can
    stand in a namespace without a class. `above` is the folder that was scanned.
    """

    def __init__(self, finds_by: str = "path", above: str = "") -> None:
        self.finds_by, self._above = finds_by, above
        self._files: dict[str, Links] = {}
        # The files that define a name, for each kind of name.
        self._classes, self._functions, self._constants = Table(), Table(), Table()
        # The files by their path without an extension, and those paths by their last word.
        self._by_path: dict[str, list[str]] = defaultdict(list)
        self._by_word: dict[str, list[str]] = defaultdict(list)
        self._found: dict[tuple[str, str], tuple[str, ...]] = {}
        self._passed_on: dict[Key, PassedOn | None] = {}
        # The names of the functions that pass a text on, and those that a file gives to something it brings in.
        self._names: set[str] = set()
        self._renamed: set[str] = set()
        # The steps left for one file, where they are counted.
        self._left: int | None = None
        # The places that the last name looked up can mean, when there is more than one.
        self._either: list[tuple[str, str]] = []
        # The function that the last call looked up means.
        self.meant: Key | None = None

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self._names)

    def add(self, path: str, links: Links) -> None:
        self._files[path] = links
        for name in links.classes:
            self._classes.add(name, links.module_of(name), path)
        for owner, name, _ in links.functions:
            if not owner:
                self._functions.add(name, links.module_of(name), path)
            elif self.finds_by == "folder":
                # A method can stand in another file than its type.
                self._functions.add(f"{owner}.{name}", links.module, path)
        for owner, name in links.texts:
            if not owner:
                self._constants.add(name, links.module_of(name), path)
        self._renamed.update(name for name, (_, original) in links.imports.items() if name != original)
        short = module_path(path)
        self._by_path[short].append(path)
        self._by_word[short.rpartition("/")[2]].append(short)
        self._found.clear()
        self.pass_on(path, links.passed_on)

    def pass_on(self, path: str, found: set[PassedOn]) -> set[str]:
        """Adds functions that hand a text on, and gives the names of those that are new or not what they were."""
        changed = set()
        for one in found:
            key = path, one.owner, one.name, one.arity
            before = self._passed_on.get(key, one)
            # It may hand on two of its parameters, or one in two ways.
            now = one if before == one else self._both(before, one)
            if key not in self._passed_on or now != before:
                changed.add(one.name)
                self._names.add(one.name)
                self._passed_on[key] = now
        return changed

    @staticmethod
    def _both(one: PassedOn | None, other: PassedOn) -> PassedOn | None:
        if one is None or (one.index, one.keyword) != (other.index, other.keyword):
            return None
        return min(one, other, key=lambda p: (p.goes_to != "screen", p.goes_to, p.has_cause))

    # Where a name comes from.

    def _spend(self, steps: int = 1) -> None:
        if self._left is not None:
            self._left -= steps
            if self._left < 0:
                raise TooMuchWork

    def _imports(self, path: str) -> dict[str, tuple[str, str]]:
        return self._files[path].imports if path in self._files else {}

    def _find(self, table: Table, name: str, path: str) -> tuple[str, str] | None:
        """The file that defines a name used in `path`, and its name there."""
        self._spend()
        if path in table.files(name):
            return path, name
        if self.finds_by in SIGNS:
            return self._in_namespace(table, name, path)
        if self.finds_by == "folder":
            return self._in_folder(table, name, path)
        if "." in name:
            head, _, name = name.rpartition(".")
            module = self._module(head, path)
        else:
            module, original = self._imports(path).get(name, ("", ""))
            name = original if original != "default" else name
        return self._handed_on(table, name, module, path) if module else None

    def _in_folder(self, table: Table, name: str, path: str) -> tuple[str, str] | None:
        """The same where all files of a folder know each other, and others are brought in by the end of their path."""
        links = self._files.get(path)
        if links is None:
            return None
        head, _, last = name.rpartition(".")
        if head not in links.imports:
            return self._one(table.within(links.module, name), last)
        words = links.imports[head][0].split("/")
        self._spend(len(words))
        # A library is brought in by its whole path, as in `log`.
        for start in range(1, len(words)):
            found = table.within("/".join(words[start:]), last)
            if found:
                return self._one(found, last)
        return None

    def _in_namespace(self, table: Table, name: str, path: str) -> tuple[str, str] | None:
        """The same where a file says its namespace, and the others in it need not be named."""
        sign, links = SIGNS[self.finds_by], self._files.get(path)
        if links is None:
            return None
        if self.finds_by in ("using", "include", "constant"):
            return self._in_use(table, name, links)
        head, _, rest = name.partition(sign)
        plain = False
        if not head:
            full = rest
        elif head in links.imports:
            full = sign.join(part for part in (*links.imports[head], rest) if part)
        elif rest and self.finds_by == "package":
            full = name
        else:
            full, plain = f"{links.module}{sign}{name}", not rest
        module, _, last = full.rpartition(sign)
        found = table.within(module, last)
        if not found and plain and self.finds_by == "namespace" and table is not self._classes:
            # PHP takes a function or a constant without a namespace when the file's own has none.
            found = table.within("", last)
        if not found and self.finds_by == "package":
            # A class inside another one.
            found = table.within(without_classes(module), last)
            if not found and plain:
                # `import shop.texts.*`
                self._spend(len(links.stars))
                found = list(dict.fromkeys(path for star in links.stars for path in table.within(star, last)))
        return self._one(found, last)

    def _in_use(self, table: Table, name: str, links: Links) -> tuple[str, str] | None:
        """The same where a file names whole namespaces: first its own and those around it, then the others."""
        head, _, rest = name.partition(".")
        if head in links.imports:
            name = ".".join(part for part in (*links.imports[head], rest) if part)
        before, _, last = name.rpartition(".")
        words = links.module.split(".") if links.module else []
        self._spend(len(words) + len(links.stars))
        for end in range(len(words), -1, -1):
            found = table.within(".".join(part for part in (*words[:end], before) if part), last)
            if found:
                return self._whole(table, found, last) or self._one(found, last)
        found = [path for star in links.stars for path in table.within(f"{star}.{before}".rstrip("."), last)]
        return self._whole(table, found, last) or self._one(list(dict.fromkeys(found)), last)

    def _whole(self, table: Table, found: list[str], name: str) -> tuple[str, str] | None:
        """One of the files that hold a part of the same class."""
        files = [self._files[path] for path in found]
        same = table is self._classes and all(name in one.parts for one in files)
        if not same or len({one.module_of(name) for one in files}) != 1 or sum(name in one.whole for one in files) > 1:
            return None
        return found[0], name

    def _parts(self, found: tuple[str, str]) -> list[tuple[str, str]]:
        """A class with the other files that hold a part of it."""
        home, name = found
        links = self._files[home]
        if name not in links.parts:
            return [found]
        others = [path for path in self._classes.within(links.module_of(name), name) if path != home]
        self._spend(len(others))
        if sum(name in self._files[path].whole for path in (home, *others)) > 1:
            # Two classes of one name, and nothing says whose part is whose.
            return [found]
        return [found, *((path, name) for path in others if name in self._files[path].parts)]

    def _one(self, found: Sequence[str], name: str) -> tuple[str, str] | None:
        """The only file found. With more than one, nobody can say here which is meant."""
        if len(found) > 1:
            self._either = [(path, name) for path in found[:MAX_HANDED_ON]]
        return (found[0], name) if len(found) == 1 else None

    def _handed_on(self, table: Table, name: str, module: str, path: str) -> tuple[str, str] | None:
        """The file that defines `name` of `module`, also when `module` brings it in from another."""
        waiting, seen, been = [(name, module, path)], 0, set()
        while waiting and seen < MAX_HANDED_ON:
            name, module, path = waiting.pop(0)
            seen += 1
            self._spend()
            files = self._files_of(module, path)
            if len(files) != 1:
                self._one([file for file in files if file in table.files(name)], name)
                continue
            [home] = files
            if (home, name) in been:
                continue
            been.add((home, name))
            if home in table.files(name):
                return home, name
            links = self._files[home]
            if name in links.imports:
                module, original = links.imports[name]
                waiting.append((original if original != "default" else name, module, home))
            else:
                self._spend(len(links.stars))
                waiting += [(name, star, home) for star in links.stars]
        return None

    def _files_of(self, module: str, path: str) -> tuple[str, ...]:
        """The files that can be `module` for the code in `path`."""
        beside = module.startswith(".")
        key = module, path if beside else ""
        if key not in self._found:
            self._found[key] = tuple(self._look_for(module, path))
        found = self._found[key]
        if len(found) < 2 or beside:
            return found
        key = module, "/" + path.rpartition("/")[0]
        if key not in self._found:
            self._found[key] = self._nearest(found, module, path)
        return self._found[key]

    def _words_of(self, module: str) -> str:
        """The end of the path that a module has."""
        if self.finds_by == "module":
            return ALIAS.sub("", SCRIPT_END.sub("", module))
        return module.replace(".", "/")

    def _nearest(self, files: tuple[str, ...], module: str, path: str) -> tuple[str, ...]:
        """Of files that end alike, those below the same folder as the code that names them, the nearest first."""
        self._spend(len(files))
        length, here = len(self._words_of(module)) + 1, f"/{self._above}/{path}"
        roots = {file: f"/{self._above}/{module_path(file)}"[:-length] for file in files}
        around = [len(root) for root in roots.values() if here.startswith(f"{root}/")]
        return tuple(
            file for file, root in roots.items() if len(root) == max(around) and here.startswith(f"{root}/")
        ) if around else files

    def _look_for(self, module: str, path: str) -> list[str]:
        if module.startswith("."):
            beside = beside_file(module, path)
            return self._by_path.get(beside, []) if beside is not None else []
        words = self._words_of(module)
        if self.finds_by == "module" and words == module and (module.startswith("@") or "/" not in module):
            # A package, and not a file of this code.
            return []
        alike = self._by_word.get(words.rpartition("/")[2], ())
        self._spend(len(alike))
        return [
            file for short in dict.fromkeys(alike)
            if f"/{self._above}/{short}".endswith(f"/{words}") for file in self._by_path[short]
        ]

    def _module(self, name: str, path: str) -> str:
        """The module that `name` stands for in `path`, as in `import errors` or `from app import errors`."""
        module, original = self._imports(path).get(name, ("", ""))
        if original in ("*", "default") or not module:
            return module
        if self.finds_by != "path":
            return ""
        return f"{module}{original}" if module.endswith(".") else f"{module}.{original}"

    def _home(self, name: str, path: str) -> tuple[str, str] | None:
        """The file and the name of a class used in `path`."""
        found = self._find(self._classes, name, path)
        if found is None and "." in name:
            # A class inside another one.
            head, _, last = name.rpartition(".")
            outer = self._find(self._classes, head, path)
            found = (outer[0], last) if outer is not None and last in self._files[outer[0]].classes else None
        return found if found is not None and self._files[found[0]].classes[found[1]] is not None else None

    def _parents(self, name: str, path: str) -> Iterator[tuple[str, str]]:
        """A class and those it extends, as far as this scan knows them."""
        if self.finds_by == "constant":
            yield from self._mixed(name, path)
            return
        found = self._home(name, path)
        for _ in range(MAX_PARENTS):
            if found is None:
                return
            parts = self._parts(found)
            yield from parts
            # Only one part of a class has to name the one it extends.
            above = ((home, self._files[home].classes[name]) for home, name in parts)
            home, parents = next(((home, known) for home, known in above if known), ("", ()))
            if len(parents) != 1:
                return
            found = self._home(parents[0], home)

    def _mixed(self, name: str, path: str) -> Iterator[tuple[str, str]]:
        """The same in Ruby, where a class also gets what is in the modules it includes."""
        waiting, seen, tried = deque([(name, path)]), set(), 0
        while waiting and len(seen) < MAX_PARENTS and tried < MAX_TRIED:
            name, path = waiting.popleft()
            tried += 1
            found = self._home(name, path)
            if found is None:
                continue
            whole = self._files[found[0]].module_of(found[1]), found[1]
            if whole in seen:
                continue
            seen.add(whole)
            parts = self._parts(found)
            yield from parts
            self._spend(len(parts))
            # Many files can add to one class, and each can name thousands of modules.
            more = ((parent, home) for home, name in parts for parent in self._files[home].classes[name] or ())
            waiting.extend(islice(more, MAX_TRIED - tried))

    def _around(self, name: str, path: str) -> Iterator[tuple[str, str]]:
        """The modules around a class in Ruby, whose constants it can use by their own name."""
        links = self._files.get(path)
        for module in reversed(links.module_of(name).split(".") if links is not None else ()):
            if module in links.classes:
                yield from self._parts((path, module))

    # What it stands for.

    def may_pass(self, name: str, path: str, among: Container[str] | None = None) -> bool:
        """False when no function that passes a text on can be called `name` in `path`."""
        among = self._names if among is None else among
        return name in among or name in self._renamed or self._imports(path).get(name, ("", name))[1] in among

    def _key(self, path: str, owner: str, name: str, arity: int | None) -> Key | None:
        """The function that a call means. `owner` is a class or a module, or empty when it stands alone."""
        found = None
        if owner.startswith(INSIDE):
            found = path, owner, name
        elif not owner:
            home = self._find(self._functions, name, path)
            found = (home[0], "", home[1]) if home is not None else None
        elif self.finds_by == "folder":
            home = self._find(self._functions, f"{owner}.{name}", path)
            outside = owner in self._imports(path)
            found = (home[0], "" if outside else owner, name) if home is not None else None
        else:
            for home, parent in self._parents(owner.removesuffix(OR_OUTSIDE), path):
                if (parent, name, arity) in self._files[home].functions:
                    found = home, parent, name
                    break
            else:
                home = self._outside(self._functions, owner, name, path)
                found = (home[0], "", home[1]) if home is not None else None
        if found is None or found[0] not in self._files:
            return None
        home, owner, name = found
        return (home, owner, name, arity) if self._files[home].functions[owner, name, arity] == 1 else None

    def function(self, path: str, owner: str, name: str, arity: int | None) -> PassedOn | None:
        """What the function called hands on, or None."""
        self._either = []
        self.meant = key = self._key(path, owner, name, arity)
        if key is not None or not self._either:
            return self._passed_on.get(key) if key is not None else None
        # Each of them may be the one called.
        last = re.split(r"[.\\]", owner.removesuffix(OR_OUTSIDE))[-1]
        found = [
            self._passed_on.get((home, "", known, arity)) or self._passed_on.get((home, last, name, arity))
            for home, known in self._either
        ]
        sure = [one for one in found if one is not None]
        if not sure:
            return None
        both = sure[0]
        for one in sure[1:]:
            both = self._both(both, one)
            if both is None:
                return replace(sure[0], unsure=True)
        return replace(both, unsure=len(sure) < len(found))

    def _may_report(self, path: str, owner: str, name: str, arity: int | None) -> bool:
        """True for a call to a function that hands its text on, or that did when the file was read before."""
        self._either = []
        key = self._key(path, owner, name, arity)
        return key in self._passed_on if key is not None else self.unsure

    @property
    def unsure(self) -> bool:
        """True when the name looked up last is defined in more than one file."""
        return bool(self._either)

    def texts(self, path: str, owner: str, name: str) -> tuple[tuple[Written, ...], bool] | None:
        """The texts a constant or a property can hold, and whether those are all. None when it is not known.

        The same for what a function returns, when `name` ends in `CALLED`.
        """
        self._either = []
        bare = name.removesuffix(CALLED)
        sign = name[len(bare) :]
        table = self._functions if sign else self._constants
        if not owner:
            return self._alone(self._find(table, bare, path), sign, path)
        for home, parent in self._parents(owner.removesuffix(OR_OUTSIDE), path):
            if (parent, name) in self._files[home].texts:
                return self._at(home, parent, name, path)
        if self.finds_by == "constant" and owner.endswith(OR_OUTSIDE) and not sign:
            for home, parent in self._around(owner.removesuffix(OR_OUTSIDE), path):
                if (parent, name) in self._files[home].texts:
                    return self._at(home, parent, name, path)
        return self._alone(self._outside(table, owner, bare, path), sign, path)

    def _outside(self, table: Table, owner: str, name: str, path: str) -> tuple[str, str] | None:
        """A function or a constant that stands in no class: `owner` is then a module or a namespace."""
        if self.finds_by in ("include", "package", "constant"):
            # In Java everything stands in a class, and in Kotlin and Ruby it need not.
            return self._find(table, name if owner.endswith(OR_OUTSIDE) else f"{owner}.{name}", path)
        if self.finds_by == "folder":
            return self._find(table, f"{owner}.{name}", path)
        module = self._module(owner, path)
        return self._handed_on(table, name, module, path) if module else None

    def _alone(self, home: tuple[str, str] | None, sign: str, path: str) -> tuple[tuple[Written, ...], bool] | None:
        """The same for one that stands in no class."""
        if home is None or ("", home[1] + sign) not in self._files[home[0]].texts:
            return None
        return self._at(home[0], "", home[1] + sign, path)

    def _at(self, home: str, owner: str, name: str, path: str) -> tuple[tuple[Written, ...], bool]:
        found, whole = self._files[home].texts[owner, name]
        return tuple(replace(text, path="" if home == path else home) for text in found), whole

    def helps(self, path: str, links: Links, changed: set[str], first: bool) -> bool:
        """True when reading a file again gives more, now that the others are known.

        Raises `TooMuchWork` for a file made to keep this busy.
        """
        self._left = MAX_WORK
        try:
            return any(
                self.may_pass(name, path, changed) and self._may_report(path, owner, name, n)
                for owner, name, n in links.calls
            ) or (
                first and (
                    any(self.texts(path, owner, name) is not None or self.unsure for owner, name in links.asked)
                    or any(self.error(path, name) is not None for name in links.raised)
                )
            )
        finally:
            self._left = None

    def error(self, path: str, name: str) -> tuple[str, int] | None:
        """Where a class of errors writes its own text."""
        for home, parent in self._parents(name, path):
            line = self._files[home].errors.get(parent)
            if line is not None:
                return "" if home == path else home, line
        return None


def without_extension(path: str) -> str:
    short = SCRIPT_END.sub("", path)
    return short if short != path else path.rpartition(".")[0] or path


def module_path(path: str) -> str:
    """The path that names a file: without its extension, and that of the folder for an `index` or `__init__`."""
    short = without_extension(path)
    folder, _, last = short.rpartition("/")
    if path.endswith(".rs") and last in ("mod", "lib", "main"):
        return folder
    return folder if last in ("index", "__init__") else short


def without_classes(module: str) -> str:
    """`app.errors.Texts.Inner` without the classes at its end."""
    words = module.split(".")
    while len(words) > 1 and CLASS_WORD.fullmatch(words[-1]):
        words.pop()
    return ".".join(words)


def beside_file(module: str, path: str) -> str | None:
    """The path that `./errors` or `..app.errors` stands for in the file at `path`, without its extension."""
    folder = PurePosixPath(path).parent
    if "/" not in module and module.strip("."):
        words = module.lstrip(".")
        up, parts = len(module) - len(words) - 1, words.split(".")
    elif "/" not in module:
        # `.` is this folder in both languages, and `..` the one above it.
        up, parts = len(module) - 1, []
    else:
        words = SCRIPT_END.sub("", module).split("/")
        up, parts = words.count(".."), [word for word in words if word not in ("", ".", "..")]
    if up > len(folder.parts):
        return None
    beside = PurePosixPath(*folder.parts[: len(folder.parts) - up], *parts).as_posix()
    return "" if beside == "." else beside.removesuffix("/index")

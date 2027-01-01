"""Writes a better message, from what the code says and nothing else.

A message is only offered when it is a whole one: scored like any other, it has
at least three of the four points and more than the message it replaces.
Otherwise there is none, and never one with blanks to fill in.
"""

from __future__ import annotations

import re

from .languages.base import PLACEHOLDER, mentions
from .model import LOG, SCREEN, Function, Handler, Report
from .scoring import (
    ACTION,
    CAUSE,
    EMPTY_WORDS,
    MAX_JUDGED,
    NEXT,
    PLUMBING,
    POINTS,
    PRIVATE,
    PRIVATE_WORDS,
    REASON,
    error_names,
    missing_from,
    missing_points,
    shows_raw_error,
)

# A longer text is a paragraph, and adding to it does not make it better.
MAX_TEXT = 300
MAX_NAME = 40

VERBS = frozenset(
    """add apply archive assign attach build cancel check clear clone close compile compress connect convert copy
    create decode decrypt delete deploy detach disable download draw drop enable encode encrypt execute export
    extract fetch fill find finish flush format generate get grant import index insert install invalidate join
    link list load lock lookup make mark merge migrate mount move normalize open order parse pay post prepare
    print publish purge push put query queue read rebuild refresh refund register reload remove rename render
    replace request reset resize resolve restore revert revoke rotate save schedule search send set sign start
    stop store submit subscribe swap sync synchronize translate transform truncate uninstall unlock unpublish
    unzip update upgrade upload validate verify warm wrap write zip""".split()
)
# What follows one of these in a function's name says how, and not what.
LINKING = frozenset(
    "after all as asynchronously async at before by callback batch for from handler if in into internal is multiple "
    "of on or and once operation safely sync to using via when with without".split()
)
# Words for the program's own parts, which mean nothing to a reader.
OWN_PARTS = frozenset(
    "action args arguments callback config data element event form handler helper hook info instance internal item "
    "items object params process request response result results row settings state submit value values".split()
)
# A value is named only when its last word says that it is short and can be read.
READABLE = frozenset(
    """alias bundle count date delta directory domain filename filepath folder hostname id ids ip label
    langcode line method mode name nid number path pid port position property scheme size sku slug status tid
    title uid uuid version vid weight""".split()
)
# These can hold a password or a key as well, so the word before has to say that they do not.
READABLE_AFTER = {
    "code": frozenset("country currency error exit http lang language product response state status".split()),
    "key": frozenset("array cache column config field module page plugin setting sort state translation".split()),
    "uri": frozenset(("icon", "image", "page")),
    "url": frozenset(("icon", "image", "page")),
}
# The name of a variable, and not an expression that only stands where one belongs.
NAME = re.compile(r"\$?[^\W\d]\w*")
# What would be code, or would look like a value, when the message is put into a program.
CODE_IN_TEXT = re.compile(r"[`\\]|\$\{|\{(?![\w.:]*\})")
# Words in a value's name that do not tell what it is of.
COMMON = frozenset(
    "class code default id ids key machine mode name new nid number old path title tid uid uri url vid".split()
)
WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
TEXTS = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`")
# A value by itself: not a call, not a part of an object, and not what a call is made on.
PLAIN = {
    "PHP": re.compile(r"(?<![\w$:>])\$[a-zA-Z_]\w*(?!\w|\s*(?:->|\?->|\[|::|\())"),
    "Ruby": re.compile(r"(?<![\w$.?@:])[a-z_]\w*(?![\w?!]|\s*(?:&?\.|\[|\(|:(?!:)))"),
    "Rust": re.compile(
        r"(?<![\w.:&'])(?!(?:let|mut|ref|match|as)\b)[a-z_]\w*(?!\w|\s*(?:\.|\[|\(|::|!(?!=)))"
    ),
    "": re.compile(r"(?<![\w$.?])[a-z_$][\w$]*(?![\w$]|\s*(?:\.|\?\.|\[|\())"),
}
# A text of three words or more inside a value.
SPOKEN = re.compile(r"['\"`][^'\"`\s]+\s+[^'\"`\s]+\s+[^'\"`\s]")
NOT_VALUES = frozenset(
    "and as assert await else elif empty false if in instanceof is isset new nil none not null of or return self "
    "then this true typeof undefined void".split()
)
# Conditions that hold when the value is not there, so there is nothing to show.
ABSENT = (
    r"(?:!|\bnot\s+|\bempty\(\s*|\bis_null\(\s*|!\s*isset\(\s*){name}(?![\w$])(?!\s*(?:instanceof|->|\.|\[))",
    r"(?<![\w$]){name}\s*(?:===?|is)\s*(?:null|none|undefined|false|''|\"\")",
    r"(?:null|none|undefined|false|''|\"\")\s*===?\s*{name}(?![\w$])",
    # As Ruby asks it.
    r"(?<![\w$@.]){name}(?:&?\.(?:nil|blank|empty)\?|\s*==\s*nil\b)",
    # And Rust.
    r"(?<![\w.]){name}\.is_(?:none|empty)\(\)",
)
CAUGHT = re.compile(r"\$?(e|ex|exc|err|error|exception|throwable|t)", re.IGNORECASE)
ITS_TEXT = {
    "PHP": "->getMessage()", "Twig": "", "Java": ".getMessage()", "Kotlin": ".message", "C#": ".Message",
    "C++": ".what()", "C": "",
    "Objective-C": ".description", "Go": "",
    "Python": "", "Shell": "", "Ruby": ".message", "Rust": "", "YAML": "",
}

# Words that give a reason and do not say what it is about.
BARE_REASON = frozenset("allowed empty exist exists expired found missing required supported valid".split())
# The verb after one of these is what failed, and not what to do.
FAILED_VERB = re.compile(r"\b(could not|cannot|can't|can not|unable to|failed to|not) \w+", re.IGNORECASE)

SUBJECT = re.compile(
    r"^(?P<which>(?:this|that|the|your|selected|specified|given|requested|provided)\s+)?"
    r"(?P<what>(?:[A-Za-z][\w-]*\s+){0,3}?[A-Za-z][\w-]*)"
    r"(?=\s+(?:is|are|was|were|has|have|does|do|did|could|cannot|can|can't|must|may|already|isn't|doesn't|not)\b)",
    re.IGNORECASE,
)
FIRST_SENTENCE = re.compile(r"^(?P<text>.*?[^.!?\s])(?P<end>[.!?]+)(?=\s|$)", re.DOTALL)

# What to do about a problem, by the words that name it. The first that fits is used.
# Each is true wherever its words are, so anything that needs a guess is left out.
STEPS = tuple(
    (re.compile(pattern, re.IGNORECASE), by_person, by_code)
    for pattern, by_person, by_code in (
        (r"\balready (running|started|in progress|being \w+)\b|\bis (running|in progress|locked|busy)\b",
         "Wait until it is done, then try again.", "Wait until it is done, then try again."),
        (r"\balready (exists?|taken|used|in use|banned|registered|defined|added|blocked)\b|\bmust be unique\b|"
         r"\bnot (be )?unique\b|\bduplicate\b",
         "Choose a different one.", "Use a different one."),
        (r"\bnot (installed|enabled)\b", "Install it, then try again.", "Install it, then try again."),
        (r"\bno longer (exists?|available|valid)\b", "Choose another one.", "Use another one."),
        (r"\bnot supported\b(?! (for|by|in|on|with|when)\b)|\bunsupported\b",
         "Choose one that is supported.", "Use one that is supported."),
        (r"(?<!library )(?<!package )(?<!module )(?<!extension )(?<!plugin )(?<!permission )(?<!version )"
         r"\b(is|are|field|value|must be|have to be) required\b(?! (for|by|to|in|on|with|when|if)\b)|\b"
         r"(cannot|can't|can not|must not|may not) be (empty|blank)\b|"
         r"\bno \w+( \w+)? (was|were|is|are)? ?(given|specified|provided|entered|selected|supplied|passed)\b",
         "Enter it, then try again.", "Give it a value."),
        (r"\b(not found|(does|do|did) not exist|doesn't exist|no such|could not find|"
         r"cannot find|can't find|unable to find|unknown(?! (error|problem|reason)))\b|^missing\b|\b(is|are) missing\b",
         "Check that it exists and that its name is right.", "Check that it exists and that its name is right."),
        (r"\btoo (long|large|big)\b", "Choose a smaller one.", "Use a smaller one."),
        (r"\btoo (short|small)\b", "Choose a larger one.", "Use a larger one."),
        (r"\bexpired\b", "Request a new one.", "Request a new one."),
        (r"\b(invalid|not (a )?valid|isn't valid|malformed|not allowed for)\b",
         "Check it for mistakes, then try again.", "Check its value."),
        (r"\b(permission|access) (was |is )?denied\b|\bnot (writ|read)able\b|"
         r"\bnot authori[sz]ed\b|"
         r"\b(could not|cannot|can't|unable to|failed to) (read|write|open|create|copy|move|delete|save) "
         r"(to )?(the |a )?(\w+ )?(file|directory|folder)\b",
         "Check the permissions.", "Check the permissions."),
        (r"\btimed? ?out\b|\b(could not|cannot|unable to|failed to) (connect|reach)\b|\bunreachable\b|"
         r"\bconnection (was )?(refused|lost|closed|failed)\b",
         "Check the connection, then try again.", "Check the connection, then try again."),
    )
)
IN_THE_LOG = "See the log for the cause."


def _words(name: str) -> list[str]:
    return [word.lower() for word in WORDS.findall(name)]


def _readable(name: str, goes_to: str) -> bool:
    words = _words(name)
    if not words or len(name) > MAX_NAME or PLUMBING.match(name):
        return False
    if words[-1] == "ip":
        # An address of a visitor is private. One that a person just typed is shown to that person only.
        return goes_to == SCREEN
    known = words[-1] in READABLE or words[-2:-1] and words[-2] in READABLE_AFTER.get(words[-1], ())
    return bool(known) and not PRIVATE.search(name) and PRIVATE_WORDS.isdisjoint(words)


def _absent(name: str, condition: str) -> bool:
    return any(re.search(p.replace("{name}", re.escape(name)), condition, re.IGNORECASE) for p in ABSENT)


def _item(
    function: Function | None, conditions: list[str], goes_to: str, language: str, errors: set[str], about: str = ""
) -> str:
    """The value that the error is about.

    That is one that was just tested, or else one that the function was given and
    that the words in `about` name. Any other could mislead.
    """
    pattern = PLAIN.get(language, PLAIN[""])
    # The empty texts stay, for they say that a value is not there.
    tests = [TEXTS.sub(lambda m: m.group() if len(m.group()) == 2 else "0", c) for c in conditions]
    offered = [n for test in tests for n in pattern.findall(test) if n.lower() not in NOT_VALUES]
    about_words = set(_words(about))
    offered += [
        name for name in (function.parameters if function else ())
        if not about or about_words & (set(_words(name)) - COMMON) or _words(name)[-1:] == ["name"]
        and re.search(r"\b(find|found|exist|exists|unknown|no such|load|invalid)\b", about, re.IGNORECASE)
    ]
    # One that the text names comes before one that was only tested.
    offered.sort(key=lambda name: not about_words & (set(_words(name)) - COMMON or set(_words(name))))
    for name in offered:
        if name not in errors and _readable(name, goes_to) and not any(_absent(name, test) for test in tests):
            return name
    return ""


def _label(name: str) -> str:
    return " ".join(word.upper() if word in ("id", "ip", "url", "uri", "uuid") else word for word in _words(name))


def _cause(handler: Handler | None, language: str) -> str:
    if handler is None or not handler.error_names:
        return ""
    names = sorted(
        (n for n in handler.error_names if len(n) <= MAX_NAME and NAME.fullmatch(n)),
        key=lambda n: (not CAUGHT.fullmatch(n), n),
    )
    if handler.caught in names:
        return "{" + handler.caught + ITS_TEXT.get(language, ".message") + "}"
    if not names:
        return ""
    return "{" + names[0] + (ITS_TEXT.get(language, ".message") if CAUGHT.fullmatch(names[0]) else "") + "}"


def _from_name(function: Function | None, item: str) -> str:
    """What the function was doing, when its name says so: `saveInvoice` is `Could not save invoice`."""
    words = _words(function.name) if function else []
    if not words or words[0] not in VERBS:
        return ""
    what = []
    for word in words[1:]:
        if word in LINKING or word.isdigit():
            break
        what.append(word)
    if any(word in OWN_PARTS for word in what) or len(what) > 4:
        return ""
    if not item:
        return f"Could not {words[0]} the {' '.join(what)}" if what else ""
    label = _label(item)
    if not what:
        return f"Could not {words[0]} the {label} {{{item}}}"
    if words[-1] in _words(item) or _words(item)[-1] in ("id", "nid", "uid", "tid", "vid", "name", "number", "uuid"):
        return f"Could not {words[0]} the {' '.join(what)} {{{item}}}"
    return f"Could not {words[0]} the {' '.join(what)} ({label}: {{{item}}})"


def _name_item(text: str, item: str) -> str:
    """Puts the value beside the words for it, or in brackets behind the sentence."""
    subject = SUBJECT.match(text)
    if subject and set(_words(item)) & {w.lower() for w in re.findall(r"\w+", subject["what"])}:
        which = subject["which"] or ""
        if which.strip().lower() in ("this", "that"):
            which = "The " if which[0].isupper() else "the "
        return f"{which}{subject['what']} {{{item}}}{text[subject.end():]}"
    note = f" ({_label(item)}: {{{item}}})"
    sentence = FIRST_SENTENCE.match(text)
    if sentence:
        return sentence["text"] + note + text[sentence.end("text"):]
    return text + note


def _without_error(text: str, values: list[str], names: set[str]) -> str:
    """The author's words, without the text of the caught error at the end of them."""
    for value in values:
        if mentions(value, names):
            text = text.replace("{" + value + "}", "")
    return re.sub(r"[\s:;,.(\[-]*[)\]]?\s*$", "", text) if text.strip() else ""


def _sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", "!", "?")) else text + "."


def _step(text: str, goes_to: str) -> str:
    plain = re.sub(r"\{[^{}]*\}", " ", text)
    if re.search(r"\blogs?\b", plain, re.IGNORECASE):
        # It says where to look.
        return ""
    for pattern, by_person, by_code in STEPS:
        if pattern.search(plain):
            return by_person if goes_to == SCREEN else by_code
    return ""


def _missing(text: str, has_item: bool, has_cause: bool) -> list[str]:
    return missing_from(re.sub(r"\{[^{}]*\}", " ", text), has_item, has_cause)


def better_message(report: Report, language: str) -> str:
    """A better message for `report`, or an empty text when the code does not tell enough."""
    handler, function, to = report.handler, report.function, report.goes_to
    names = error_names(report)
    values = report.message.values if report.message else []
    original = " ".join(report.message.text.split()) if report.message else ""
    if len(original) > MAX_TEXT or re.search(r"</?[a-zA-Z]", original):
        return ""
    if report.message and CODE_IN_TEXT.search(report.message.literal[:MAX_JUDGED]):
        return ""
    if any(SPOKEN.search(value) for value in values):
        # The words are inside another call, and a message without them would say less.
        return ""
    own_item = any(not mentions(value, names) for value in values) or bool(PLACEHOLDER.search(original))
    literal = report.message.literal[:MAX_JUDGED] if report.message else ""
    telling = any(w not in EMPTY_WORDS | BARE_REASON for w in re.findall(r"[^\W\d_]{2,}", literal.lower()))
    about = literal if telling else ""
    item = "" if own_item else _item(function, report.conditions, to, language, names, about)

    of_error = ["{" + value + "}" for value in values if mentions(value, names)]
    # What the author wrote says more than the name of a function, so it is kept when it says anything.
    text = _without_error(original, values, names) if of_error else original
    if telling:
        text = _name_item(text, item) if item else text
    else:
        said = text.rstrip(".!? ")
        text = _from_name(function, item)
        if not text or (own_item and "{" not in text):
            return ""
        if said and REASON.search(said) and "{" not in said:
            text += f": {said[0].lower()}{said[1:]}"

    if telling and shows_raw_error(report) and not all(value in original for value in of_error):
        # A placeholder holds the text of the error, and nothing says which one.
        return ""
    # A placeholder such as `@message` may hold the cause already.
    given = telling and not all(value in original for value in of_error)
    cause = "" if to == SCREEN or given else _cause(handler, language)
    logged = handler is not None and handler.is_logged
    if cause:
        text = f"{text.rstrip('.!?: ')}: {cause}"
    text = _sentence(text)
    has_item, has_cause = own_item or bool(item), bool(cause) or report.has_cause or (to == SCREEN and logged)
    if NEXT in _missing(FAILED_VERB.sub(" ", text), has_item, has_cause):
        in_the_log = to == SCREEN and logged and not re.search(r"\blogs?\b", text, re.IGNORECASE)
        step = IN_THE_LOG if in_the_log else _step(text, to)
    else:
        step = ""
    # The advice says what to do and nothing else, so its words do not count for the other points.
    missing = [point for point in _missing(text, has_item, has_cause) if point != NEXT or not step]
    text = f"{text} {step}".rstrip()
    if step == IN_THE_LOG and CAUSE in missing:
        missing.remove(CAUSE)
    before = missing_points(report) if report.message else POINTS
    if text.rstrip(".") == original.rstrip(".") or ACTION in missing or len(missing) > min(1, len(before)):
        return ""
    return text if len(text) <= 2 * MAX_TEXT else ""


def message_for_catch(handler: Handler, language: str) -> str:
    """What a catch that reports nothing could write in the log, or an empty text."""
    item = _item(handler.function, [], LOG, language, handler.error_names)
    text, cause = _from_name(handler.function, item), _cause(handler, language)
    return f"{text}: {cause}." if text and item and cause else ""

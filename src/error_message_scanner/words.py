"""The words the reports use, for a reader who has never seen this scanner."""

from __future__ import annotations

import re

from .scoring import ACTION, CAUSE, ITEM, NEXT

# Each kind of finding: what to call it, and what it means.
RULES = {
    "silent-catch": ("Hidden error", "An error is caught, and nobody is told that it happened."),
    "lost-cause": ("Lost cause", "A new error takes the place of the first one, and what really went wrong is lost."),
    "suppressed-error": ("Error switched off", "Errors are switched off here, so nobody is told when this fails."),
    "no-message": ("Error without a message", "The program reports an error and does not say what went wrong."),
    "vague-message": ("Message that says too little", "Whoever reads the message cannot tell what went wrong."),
    "weak-message": ("Message that could say more", "The message says what went wrong and leaves out what would help."),
    "raw-error-on-screen": (
        "Technical text shown to a person",
        "The text of an error is meant for programmers, and here a person using the program gets to see it.",
    ),
}
# How bad it is, in the order of `--fail-on`.
LEVELS = {
    "high": ("SERIOUS", "an error, or what caused it, is lost, so finding out what went wrong is hard"),
    "medium": ("IMPORTANT", "an error can be missed or misunderstood"),
    "low": ("MINOR", "people get a message, and it could be better"),
}
LEFT_OUT = {
    ACTION: "what the program was doing",
    ITEM: "which item it is about",
    CAUSE: "why it failed",
    NEXT: "what to do next",
}
KEEP_IN_LOG = "Write the text of the error in the log, so that it is not lost."
EXAMPLE = "Could not save invoice 412: the database is locked. Try again in a minute."
SIGNS = {"Python": "# {}", "Shell": "# {}", "PHP": "// {}", "JavaScript": "// {}", "TypeScript": "// {}",
         "Java": "// {}", "Twig": "{{# {} #}}"}
# What a catch looks like that gives the error a name.
NAMED = {"PHP": ("$e", "catch (\\Exception $e)"), "Java": ("e", "catch (Exception e)")}
NAME = re.compile(r"\$?[^\W\d]\w{0,39}")


def join(parts: list[str], last: str = "or") -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + f" {last} " + parts[-1]


def left_out(missing: list[str], last: str = "or") -> str:
    return join([LEFT_OUT[point] for point in missing], last)


def on_purpose(language: str, source: str = "") -> str:
    """How to say that a finding is meant, in a comment of the language. A page has markup and scripts."""
    sign = SIGNS.get(language) or ("<!-- {} -->" if source.startswith(("{", "<")) else "// {}")
    comment = sign.format("error-scan: ok <your reason>")
    return f"If this is on purpose, say why in a comment here: {comment}"


def silent_catch(broad: bool, language: str, better: str, source: str) -> tuple[str, str]:
    """What is wrong with a catch that says nothing, and the ways to fix it, one on each line."""
    what = "If anything goes wrong here" if broad else "If this error happens"
    log = f"Write the error in the log, for example: {better}" if better else (
        "Write the error in the log, and say what the program was doing."
    )
    leave = "Do not catch it here, or raise it again, so that the code that called this can deal with it."
    return (
        f"{what}, it looks as if nobody is told: this scanner found no message and nothing in the log.",
        "\n".join((log, leave, on_purpose(language, source))),
    )


def shown_to_a_person(better: str, logged: bool) -> str:
    """What to do with the text of an error that a person sees. It must not get lost when it is taken away there."""
    show = f"Show this instead: {better}" if better else "Say in plain words what failed and what to do next."
    return show if logged else f"{show}\n{KEEP_IN_LOG}"


def lost_cause(language: str, caught: str, source: str) -> tuple[str, str]:
    name, like = NAMED.get(language, ("error", "catch (error)"))
    first = "" if NAME.fullmatch(caught) else f"Give the caught error a name, as in `{like}`. "
    name = name if first else caught
    keep = {
        "Python": "Take out `from None`, so that the first error is kept.",
        "PHP": f"{first}Then give it to the new one as its `previous` argument, for example: "
        f"new ...($message, previous: {name})",
        "Java": f"{first}Then give it to the new one as its cause, for example: new ...(message, {name})",
    }.get(
        language,
        f"{first}Then give it to the new one as its cause, for example: new Error(message, {{ cause: {name} }})",
    )
    if not first:
        keep = keep.replace("Then give it", "Give the first error")
    return (
        "A new error is raised here and the first one is thrown away. Whoever reads the new one cannot see what really "
        "went wrong.",
        f"{keep}\n{on_purpose(language, source)}",
    )


def switched_off(language: str, source: str) -> tuple[str, str]:
    how = {"PHP": "The @ sign switches off errors here", "Python": "`suppress` switches off errors here"}
    out = {"PHP": "Take out the @ sign, check the result", "Python": "Catch the error instead"}
    return (
        f"{how.get(language, 'Errors are switched off here')}. If this fails, nobody is told.",
        f"{out.get(language, 'Check the result')}, and write in the log what failed.\n{on_purpose(language, source)}",
    )


NOT_CHECKED_COMMAND = (
    "The error text of this command is thrown away, and nothing checks whether it worked. If it fails, nobody is told.",
    "Let the error text through, by taking out the part that throws it away.\n"
    f"Check whether the command worked, and say what failed when it did not.\n{on_purpose('Shell')}",
)
MISSING_TEMPLATE = (
    "If this template is missing, that part of the page is left out and nobody is told.",
    f"Take out `ignore missing`, so that a missing template is noticed.\n{on_purpose('Twig')}",
)

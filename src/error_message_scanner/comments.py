"""Reads what a comment says about a function or a class, without its signs, tags and lists of parameters."""

from __future__ import annotations

import re

# What is read of a comment, and what is kept of its words.
MOST_READ = 6000
MOST_KEPT = 400

# The signs that begin and end a comment or one of its lines.
OPENS = re.compile(r"^\s*(?:/\*[*!]*|///?!?|#+!?|<!--)")
CLOSES = re.compile(r"\*+/\s*$|-->\s*$")
STAR = re.compile(r"^\s*(?:\*(?!\w*\*)|///?!?|#+)\s?")
DOCSTRING = re.compile(r"^[a-zA-Z]{0,2}('''|\"\"\"|'|\")(.*?)(?:\1)?$", re.DOTALL)
# What C# writes around its words.
SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.DOTALL | re.IGNORECASE)
REMARKS = re.compile(r"<remarks>(.*?)</remarks>", re.DOTALL | re.IGNORECASE)
XML = re.compile(
    r"^\s*<(?:summary|inheritdoc|param|returns|remarks|exception|typeparam|value|example)\b", re.IGNORECASE
)
NAMED_TAG = re.compile(r"<(?:see|seealso|paramref|typeparamref)\s+\w+=\"(?:\w:)?([^\"<>]*)\"\s*/>")
EXAMPLE = re.compile(r"<(pre|code)\b[^<>]{0,100}>[^<]*\n.*?</\1>|```.*?```", re.DOTALL | re.IGNORECASE)
ITEM = re.compile(r"<li>\s*", re.IGNORECASE)
PARAGRAPH = re.compile(r"</?(?:p|para|br)\s*/?>", re.IGNORECASE)
TAG = re.compile(r"</?[a-zA-Z][\w:-]{0,30}(?:\s[^<>]{0,300})?/?>")
ENTITIES = {"&lt;": "<", "&gt;": ">", "&quot;": '"', "&amp;": "&"}
# `{@link Order}`, `{@code null}`.
INLINE_TAG = re.compile(r"\{@(?:link|linkplain|code|literal|see)\s+([^{}]*)\}")
# The lists that follow the words: `@param`, `:param x:`, `Args:` and a heading with a line below it.
# What Doxygen writes before the words themselves.
BRIEF = re.compile(r"^(\s*)[@\\](?:brief|short|details)\s+", re.MULTILINE)
LISTS = re.compile(
    r"^\s*(?:@\w|\\[a-z]{2}|:(?:param|type|returns?|rtype|raises?)\b"
    r"|(?:Args|Arguments|Parameters|Params|Returns?|Raises|Yields|Throws|Examples?|Usage|Attributes)\s*:?\s*$)"
)
# One of those lists on the same line as the words.
LIST_BEHIND = re.compile(r"\s@(?:param|returns?|throws|exception|see|since|var|deprecated)\b.*$")
INHERITED = re.compile(r"\{?@inheritdoc\}?|<inheritdoc\b", re.IGNORECASE)
# What is written for a program or a lawyer, and code that is switched off.
NO_WORDS = re.compile(
    r"^\W*(?:eslint|jshint|jslint|prettier|istanbul|c8 ignore|webpack|phpcs|phpstan|psalm|noqa|type:|pylint|mypy|ruff|"
    r"pragma|fmt:|isort|shellcheck|noinspection|resharper|@?ts-|@codeCoverage|error-scan:|region\b|endregion\b)"
    r"|\bcopyright\b|\blicen[cs]ed? (?:under|agreement|terms)\b|SPDX-", re.IGNORECASE,
)
CODE = re.compile(r"[;{}]\s*$|^\s*(?:\}|</)")
RULED = re.compile(r"^[\W_]*$")
WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_a-zA-Z]+")
# Words that add nothing to a name.
FILLER = frozenset(
    "a an the this that is are of for to and class method function constructor object instance new creates create "
    "constructs construct initializes initialises initialize initialise gets get sets set default helper interface "
    "struct record".split()
)
ENDS = (".", "!", "?", ":", ";", ",")


def _stem(word: str) -> str:
    word = word.lower()
    for end in ("ies", "es", "s"):
        if word.endswith(end) and len(word) > len(end) + 2:
            return word[: -len(end)] + ("y" if end == "ies" else "")
    return word.removesuffix("e")


def _only_the_name(text: str, names: tuple[str, ...]) -> bool:
    """True for `Gets the order.` above `getOrder`, which says no more than the name does."""
    known = {_stem(word) for name in names for word in WORD.findall(name)}
    return all(word.lower() in FILLER or _stem(word) in known for word in WORD.findall(text))


def _shorter(text: str) -> str:
    """The text up to the end of a sentence or of a word, when it is too long."""
    if len(text) <= MOST_KEPT:
        return text
    part = text[:MOST_KEPT]
    end = max(part.rfind(f"{sign} ") for sign in ".!?")
    if end >= MOST_KEPT // 2:
        return f"{part[: end + 1]} ..."
    return f"{part.rsplit(' ', 1)[0].rstrip(',;:')} ..."


def _words(text: str) -> str:
    text = NAMED_TAG.sub(r"\1", INLINE_TAG.sub(r"\1", BRIEF.sub(r"\1", text)))
    text = TAG.sub("", PARAGRAPH.sub("\n\n", ITEM.sub("\n- ", EXAMPLE.sub("\n\n", text))))
    for sign, letter in ENTITIES.items():
        text = text.replace(sign, letter)
    paragraphs: list[list[str]] = [[]]
    for line in text.split("\n"):
        line = line.strip()
        if LISTS.match(line):
            break
        if RULED.match(line):
            # An empty line, or one that is only drawn.
            paragraphs.append([])
        else:
            paragraphs[-1].append(LIST_BEHIND.sub("", line))
    joined = [" ".join(" ".join(lines).split()) for lines in paragraphs if lines]
    following = [*(one[:1].islower() for one in joined[1:]), False]
    return " ".join(
        one if one.endswith(ENDS) or goes_on else f"{one}." for one, goes_on in zip(joined, following, strict=False)
    )


def _without_signs(comment: str) -> str:
    lines = CLOSES.sub("", OPENS.sub("", comment, count=1)).split("\n")
    return "\n".join([lines[0], *(STAR.sub("", line, count=1) for line in lines[1:])])


def what_it_says(comment: str, names: tuple[str, ...], docstring: bool = False) -> str:
    """The words of a comment, or an empty text when it says nothing that the names do not say.

    Nothing is added to them, except for a full stop between two paragraphs.
    """
    comment = comment[:MOST_READ]
    if docstring:
        found = DOCSTRING.match(comment)
        text = found[2] if found is not None else ""
    else:
        text = _without_signs(comment)
    if INHERITED.search(text) or NO_WORDS.search(text):
        return ""
    if XML.search(text):
        text = "\n\n".join(part for kind in (SUMMARY, REMARKS) for part in kind.findall(text))
    elif not docstring and not comment.lstrip().startswith("/**") and any(map(CODE.search, text.split("\n"))):
        return ""
    words = _words(text)
    return "" if _only_the_name(words, names) else _shorter(words)

"""Reads Vue components: the scripts, the code in the template, and the text a person is shown."""

from __future__ import annotations

import html
import re

from tree_sitter import Node

from ..model import SCREEN, FileFacts, Message
from ..rules import CallRule, Rules
from .base import Above, Arguments, State, text_of
from .javascript import FUNCTIONS, JavaScriptPack
from .svelte import HAS_FUNCTION, Component, SveltePack
from .twig import MARK, MAX_BROKEN, STRING, TAG, Gathered, Piece, _unquote
from .typescript import TypeScriptPack

# What a component is made of. Every other block, such as `<docs>` or `<i18n>`, holds no code of its own.
BLOCK = re.compile(r"<!--|<([A-Za-z][\w-]*+)")
TEMPLATE = re.compile(r"<!--|<(/?)template(?![\w-])", re.IGNORECASE)
LANG = re.compile(r"""(?<![\w:-])lang\s*=\s*["']?([\w/-]+)""", re.IGNORECASE)
TYPED = {"ts", "tsx", "typescript"}
READ = TYPED | {"js", "jsx", "javascript", "babel", "html"}
# An attribute whose value is code: `:title="..."`, `@click="..."` and `v-text="..."`.
BOUND = re.compile(
    r"""(?<=[\s"'])(?P<name>[:@][\w.:\[\]-]++|v-[\w.:\[\]-]++)\s*+=\s*+(?:"(?P<one>[^"]*+)"|'(?P<two>[^']*+)')"""
)
# How a function in `@click` begins. Everything else there is a row of statements.
IS_FUNCTION = re.compile(
    r"\s*+(?:(?:async\b\s*+)?(?:[\w$]++|\([^()]*+\))\s*+(?::[^=]{0,200}+)?=>|(?:async\s++)?function\b)"
)
SHOWS = {"v-text", "v-html"}
# `$t('...')`, `i18n.t('...')`, and `t('app', '...')`, where the name of the app or of the text stands first.
TRANSLATES = re.compile(
    rf"(?<![\w$])(?:[\w$]+\.)?\$?(?:tc?|_)\(\s*+(?:(?:{STRING})\s*+,\s*+)?({STRING})(?:\s*+\))?", re.DOTALL
)
# The name of a text kept elsewhere: `errors.failed`, and `hostRequired` where the text is asked for.
NAME_OF_TEXT = re.compile(r"[^\s._:{]*[._:{]\S*|\w*[a-z0-9][A-Z]\w*|\d+[a-z]\w*")
# The same inside a call, where a word such as `error` in it is not the caught error.
NAMED_TEXT = re.compile(r"""(?<![\w$])\$?tc?\(\s*+(?:'[^'\s]*+'|"[^"\s]*+")""")
# Components that show a box, and what makes it one for an error.
BOX = re.compile(r"(?:^|-|[a-z])(?:alert|message|banner|callout|note-?card|notification)$", re.IGNORECASE)
KIND = re.compile(
    r"""(?<![\w:-])(?:type|variant|severity|color|status)\s*+=\s*+["']?(?:error|danger|negative)(?![\w-])""",
    re.IGNORECASE,
)
# Where such a component is given its text.
SAID = re.compile(
    r"""(?<=[\s"'])(:|v-bind:)?(?:title|message|text|heading|description|label)\s*+=\s*+(?:"([^"]*+)"|'([^']*+)')"""
)
# What the code sets for the page to show: `error.value = '...'` and `this.errorMessage = '...'`.
HOLDS_ERROR = re.compile(r"err(?:or|msg)?s?(?![a-z])|error|fail|problem", re.IGNORECASE)
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True, in_catch=True)
# What component libraries call to show a message: `this.$message.error('...')`, `$notify({type: 'error', ...})`.
TELLS = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True)
TELLER = re.compile(r"(?:^|\.)\$?(?:el)?(?:message|messageBox|toast|notify|notification)$", re.IGNORECASE)
TELLING = {"error", "warning", "warn"}
TELLS_KIND = {"$message", "$notify", "$toast", "ElMessage", "ElNotification", "notify", "add", "open", "create"}
OF_ERROR = re.compile(r"""\b(?:type|severity|color|status|variant)\s*:\s*['"](?:error|danger|negative)['"]""")
TELLS_ERROR = {"toastError", "notifyError"}
# Values that take a message away.
CLEARED = {"null", "undefined", "false", "''", '""', "``", "[]", "{}", "0"}
CAPTURES = {"onErrorCaptured", "errorCaptured"}


class _InComponent:
    """What the script of a component has beside the language it is written in."""

    text_name = NAME_OF_TEXT

    def arguments(self, listed: Node | None) -> Arguments:
        given = super().arguments(listed)
        given.source = NAMED_TEXT.sub("t(", given.source)
        return given

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        if node.type == self.call_type and self.split(node)[1] == "t":
            given = self.given(node).positional
            text = text_of(given[0])[1:-1] if given and given[0].type in self.string_types else ""
            if NAME_OF_TEXT.fullmatch(text):
                # The name of the text, such as `error.failed`, is not the caught error.
                message.add_value("t()")
                message.values += self.telling_values(given[1:])
                return
        super().fill_message(node, message, rules, depth)

    def visit_call(self, node: Node, state: State) -> None:
        receiver, name = self.split(node)
        given = self.given(node)
        tells = name in TELLS_ERROR or (name in TELLING and TELLER.search(receiver) is not None)
        if not tells and name in TELLS_KIND:
            tells = OF_ERROR.search(given.source[:2000]) is not None
        if not tells or state.rules.find_call(receiver, name, given) is not None:
            super().visit_call(node, state)
            return
        state.note_call(node, name)
        self.note_told(given, TELLS, state)
        state.report(node, f"{receiver}.{name}" if receiver else name, TELLS, given, False)

    def is_handler(self, node: Node, above: Above | None) -> bool:
        """`errorCaptured` and `onErrorCaptured` are given the errors of the components inside this one."""
        if super().is_handler(node, above):
            return True
        if node.type == "method_definition":
            return text_of(node.child_by_field_name("name")) in CAPTURES
        if node.type not in FUNCTIONS or above is None:
            return False
        if above.node.type == "pair":
            return text_of(above.node.child_by_field_name("key")) in CAPTURES
        call = above.above.node if above.node.type == "arguments" and above.above is not None else None
        return call is not None and call.type == self.call_type and self.split(call) == ("", "onErrorCaptured")

    def split(self, node: Node) -> tuple[str, str]:
        receiver, name = super().split(node)
        return receiver, "t" if name in ("$t", "$tc", "tc") else name

    def given(self, node: Node) -> Arguments:
        """`t('app', 'Could not save')` gives the name of the app or of the text first."""
        given = super().given(node)
        if node.type == self.call_type and len(given.positional) > 1 and self.split(node)[1] == "t":
            if all(one.type in self.string_types for one in given.positional[:2]):
                del given.positional[0]
        return given

    def visit_assignment(self, node: Node, left: Node, right: Node, state: State) -> None:
        super().visit_assignment(node, left, right, state)
        if state.handler is None:
            return
        value = text_of(right)[:300]
        if value not in CLEARED and HOLDS_ERROR.search(f"{text_of(left)[:100]} {value}"):
            # `state.value = {type: 'error'}` is what the page shows afterwards.
            state.note_error_use()
        if left.type != "member_expression":
            return
        owner, name = left.child_by_field_name("object"), text_of(left.child_by_field_name("property"))
        if name == "value":
            # `error.value` of a `ref`, which may stand in an object of its own.
            owner_name = text_of(owner.child_by_field_name("property")) or text_of(owner)
        else:
            owner_name = name
        if not HOLDS_ERROR.search(owner_name[:100]):
            return
        shown = Arguments([right], {}, text_of(right))
        self.note_told(shown, SHOWN, state)
        if self.holds_text(right, state.rules):
            state.report(node, text_of(left)[:100], SHOWN, shown, False)


class _Script(_InComponent, JavaScriptPack):
    """The script of a component in JavaScript."""


class _TypedScript(_InComponent, TypeScriptPack):
    """The script of a component in TypeScript."""


class _TypedMarkup(_TypedScript):
    """The same with markup in it."""

    def grammar(self, extension: str = "") -> object:
        return super().grammar(".tsx")


class VuePack(SveltePack):
    name = "Vue"
    extensions = (".vue",)

    def __init__(self) -> None:
        super().__init__()
        self._scripts, self._typed, self._markup = _Script(), _TypedScript(), _TypedMarkup()

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        component = VueComponent(source.decode("utf-8", "replace").replace(MARK, " "))
        typed = self._markup if component.has_markup else self._typed
        return component.read(typed if component.typed else self._scripts, rules)


class VueComponent(Component):
    def __init__(self, source: str) -> None:
        # Opening tags that never end.
        self.broken = 0
        self.has_markup = False
        # Code in attributes, and whether it is a row of statements.
        self.bound: dict[tuple[int, int], bool] = {}
        super().__init__(source)

    def _take_apart(self) -> str:
        source, text, length, place, look = self.source, [], 0, 0, 0

        def hole(kind: str, body: str, start: int, end: int) -> None:
            """Puts one mark in place of a part of the file."""
            nonlocal length, place
            text.append(source[place:start])
            length += start - place
            self.pieces.append(Piece(kind, body, start, end, length))
            text.append(MARK)
            length += 1
            place = end

        while block := BLOCK.search(source, look):
            if block.group() == "<!--":
                look = self._after("-->", block.end())
                continue
            tag = TAG.match(source, block.start()) if self.broken < MAX_BROKEN else None
            if tag is None:
                self.broken += 1
                look = block.end()
                continue
            look = tag.end()
            name, language = tag.group(2).lower(), LANG.search(tag.group(3))
            known = language is None or language.group(1).lower() in READ
            if tag.group(1) or tag.group(3).endswith("/"):
                if name in ("script", "style"):
                    # `<script src="./a.js" />` has no end for the reader of the page to look for.
                    hole("{#", "", tag.start(), tag.end())
                continue
            if name == "template" and known:
                look = self._template_end(tag.end())
                here = tag.end()
                while (begins := source.find("{{", here, look)) >= 0:
                    # Vue takes the first one, whatever stands inside.
                    ends = source.find("}}", begins + 2, look)
                    if ends < 0:
                        self.facts.partly_read = True
                        break
                    here = ends + 2
                    body = source[begins + 2 : ends]
                    if HAS_FUNCTION.search(body):
                        self.functions.append((begins + 2, ends))
                        hole("{#", "", begins, here)
                    else:
                        hole("{{", body.strip(), begins, here)
                continue
            end = self._template_end(look) if name == "template" else self._closing(name, look)
            look = end
            if name == "script" and known:
                self.typed = self.typed or (language is not None and language.group(1).lower() in TYPED)
                self.has_markup = self.has_markup or (language is not None and language.group(1).lower() == "tsx")
            elif name != "style":
                # Pug and CoffeeScript are languages of their own.
                self.facts.partly_read |= name in ("template", "script")
                hole("{#", "", tag.start(), end)
        self.facts.partly_read |= self.broken >= MAX_BROKEN
        text.append(source[place:])
        return "".join(text)

    def _after(self, sign: str, place: int) -> int:
        end = self.source.find(sign, place)
        return end + len(sign) if end >= 0 else len(self.source)

    def _closing(self, name: str, place: int) -> int:
        closing = re.compile(rf"</{re.escape(name)}(?![\w-])", re.IGNORECASE).search(self.source, place)
        return closing.start() if closing else len(self.source)

    def _template_end(self, place: int) -> int:
        """The end of a template that may hold others."""
        depth = 1
        while depth and (found := TEMPLATE.search(self.source, place)):
            place = found.end()
            if found.group() == "<!--":
                place = self._after("-->", place)
            elif found.group(1):
                depth -= 1
            else:
                tag = TAG.match(self.source, found.start()) if self.broken < MAX_BROKEN else None
                self.broken += tag is None
                place = tag.end() if tag else place
                depth += tag is None or not tag.group(3).endswith("/")
        return place if not depth else len(self.source)

    def _read_piece(self, piece: Piece) -> None:
        # There are no tags such as `{#await}` here.
        super(Component, self)._read_piece(piece)

    def _read_tag(self, tag: re.Match, index: int) -> int:
        box = self.box
        index = super()._read_tag(tag, index)
        if tag.group(1):
            return index
        opened = self.box if self.box is not box else None
        begins = tag.start(3)
        shown = opened or (Gathered(self.original(tag.start())) if self._is_component_box(tag) else None)
        if shown is not None and self._is_component_box(tag):
            self._add_given(tag, shown)
            if opened is None and box is None:
                self._finish(shown, self.original(tag.end()), "error box")
        for given in BOUND.finditer(tag.group(3)):
            name, which = given.group("name"), "one" if given.group("one") is not None else "two"
            start, end = (self.original(begins + place) for place in given.span(which))
            if MARK in given.group(which):
                continue
            self._read_bound(name, start, end, shown is not None)
        return index

    def _read_bound(self, name: str, start: int, end: int, in_box: bool) -> None:
        """Reads the code in an attribute. `in_box` is true for one of a box that was read already."""
        code = html.unescape(self.source[start:end])
        if name in SHOWS and self.box is not None and not self.box.paused:
            self._add_expression(code.strip(), self.box)
            return
        does = name[0] == "@" or name.startswith("v-on:")
        if (HAS_FUNCTION.search(code) or does and "(" in code) and not name.startswith(("v-for", "v-slot")):
            self.functions.append((start, end))
            self.bound[start, end] = does and not IS_FUNCTION.match(code)
        elif self.box is None and not in_box:
            self._read_texts(code, start, end)

    def _read_texts(self, code: str, start: int, end: int) -> None:
        """The translated texts in a piece of code that say something failed."""
        whole = code == self.source[start:end]
        for call in TRANSLATES.finditer(code):
            # A text with `&quot;` before it stands a little further on than its place here.
            found = Gathered(start + call.start() if whole else start)
            text = _unquote(call.group(1))
            if NAME_OF_TEXT.fullmatch(text):
                continue
            found.message.add_literal(text)
            self._finish(found, start + call.end() if whole else end, "t", only_errors=True)

    def _read_translated(self, piece: Piece) -> None:
        if piece.kind == "{{":
            self._read_texts(self.source[piece.start : piece.end], piece.start, piece.end)

    def _add_expression(self, body: str, gathered: Gathered) -> None:
        text = TRANSLATES.match(body)
        if text is not None and NAME_OF_TEXT.fullmatch(_unquote(text.group(1))):
            gathered.message.add_value(body)
            gathered.whole = False
            return
        super(Component, self)._add_expression(text.group(1) if text is not None else body, gathered)

    def _is_component_box(self, tag: re.Match) -> bool:
        """`<el-alert type="error">`, `<NcNoteCard type="error">` and similar."""
        return not tag.group(1) and BOX.search(tag.group(2)) is not None and KIND.search(tag.group(3)) is not None

    def _is_error_box(self, tag: re.Match) -> bool:
        return self._is_component_box(tag) or super()._is_error_box(tag)

    def _is_other_kind(self, tag: re.Match) -> bool:
        return not self._is_component_box(tag) and super()._is_other_kind(tag)

    def _add_given(self, tag: re.Match, shown: Gathered) -> None:
        """Puts the texts that a box is given in its attributes before those inside it."""
        for bound, one, two in SAID.findall(tag.group(3)):
            value = html.unescape(one or two).replace(MARK, " ")
            if bound:
                self._add_expression(value.strip(), shown)
                shown.message.add_literal(" ")
            else:
                shown.message.add_literal(f" {value} ")

    def _as_statement(self, start: int, end: int) -> tuple[int, int, str, str]:
        if self.bound.get((start, end)):
            # `save(); hide()`
            # A remark at its end would take the bracket with it.
            return start, end, "{", "\n}" if "//" in self.source[start:end] else "}"
        return super()._as_statement(start, end)

    def _code(self, start: int, end: int) -> str:
        code = self.source[start:end]
        return html.unescape(code) if (start, end) in self.bound else code

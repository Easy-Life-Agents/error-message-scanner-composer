"""The language packs. Each turns source code into `FileFacts`."""

from __future__ import annotations

from .base import LanguagePack
from .html import HtmlPack
from .java import JavaPack
from .javascript import JavaScriptPack
from .php import PhpPack
from .python import PythonPack
from .shell import ShellPack
from .svelte import SveltePack
from .twig import TwigPack
from .typescript import TypeScriptPack

PACKS: tuple[LanguagePack, ...] = (
    PythonPack(), PhpPack(), JavaScriptPack(), TypeScriptPack(), JavaPack(), TwigPack(), HtmlPack(),
    SveltePack(), ShellPack(),
)

BY_EXTENSION = {extension: pack for pack in PACKS for extension in pack.extensions}

"""The language packs. Each turns source code into `FileFacts`."""

from __future__ import annotations

from .base import LanguagePack
from .c import CPack
from .cpp import CppPack
from .csharp import CSharpPack
from .go import GoPack
from .html import HtmlPack
from .java import JavaPack
from .javascript import JavaScriptPack
from .kotlin import KotlinPack
from .objective_c import ObjectiveCPack
from .php import PhpPack
from .python import PythonPack
from .ruby import RubyPack
from .rust import RustPack
from .shell import ShellPack
from .svelte import SveltePack
from .twig import TwigPack
from .typescript import TypeScriptPack
from .vue import VuePack
from .yaml import YamlPack

PACKS: tuple[LanguagePack, ...] = (
    PythonPack(), PhpPack(), JavaScriptPack(), TypeScriptPack(), JavaPack(), CSharpPack(), CppPack(), CPack(),
    ObjectiveCPack(), GoPack(), KotlinPack(), RubyPack(), RustPack(), TwigPack(), HtmlPack(), SveltePack(), VuePack(),
    ShellPack(), YamlPack(),
)

BY_EXTENSION = {extension: pack for pack in PACKS for extension in pack.extensions}

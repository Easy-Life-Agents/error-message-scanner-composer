"""The language packs. Each turns source code into `FileFacts`."""

from __future__ import annotations

from .base import LanguagePack
from .java import JavaPack
from .javascript import JavaScriptPack
from .php import PhpPack
from .python import PythonPack
from .twig import TwigPack

PACKS: tuple[LanguagePack, ...] = (PythonPack(), PhpPack(), JavaScriptPack(), JavaPack(), TwigPack())

BY_EXTENSION = {extension: pack for pack in PACKS for extension in pack.extensions}

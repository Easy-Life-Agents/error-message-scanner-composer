from __future__ import annotations

import tree_sitter_typescript
from tree_sitter import Node

from .javascript import JavaScriptPack


class TypeScriptPack(JavaScriptPack):
    """JavaScript with types, which say nothing about how an error is handled."""

    name = "TypeScript"
    extensions = (".ts", ".mts", ".cts", ".tsx")
    wrapping_types = JavaScriptPack.wrapping_types | {
        "as_expression", "satisfies_expression", "non_null_expression", "type_assertion"
    }

    def grammar(self, extension: str = "") -> object:
        # `<Type>value` in one is an element in the other.
        return tree_sitter_typescript.language_tsx() if extension == ".tsx" else (
            tree_sitter_typescript.language_typescript()
        )

    def unwrap(self, node: Node) -> Node:
        return node.named_children[-1] if node.type == "type_assertion" else super().unwrap(node)

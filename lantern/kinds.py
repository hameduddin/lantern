"""Single source of truth for Lantern symbol kinds across indexing, prepare, fill, and generate."""

FUNCTION_KINDS = ("function", "method", "constructor", "destructor", "conversion", "function_template")
FUNCTION_KINDS_SET = frozenset(FUNCTION_KINDS)

TYPE_KINDS = ("class", "struct", "union", "enum", "trait", "typedef", "type_alias", "class_template")
TYPE_KINDS_SET = frozenset(TYPE_KINDS)

TYPE_NOTE_KINDS = ("class", "struct", "union", "enum", "trait", "class_template")
TYPE_NOTE_KINDS_SET = frozenset(TYPE_NOTE_KINDS)

TYPE_SYMBOL_KINDS = frozenset((
    "class", "struct", "union", "enum", "trait", "concept", "typedef", "type_alias", "class_template",
))

PUBLIC_KINDS = frozenset((*FUNCTION_KINDS, *TYPE_NOTE_KINDS, "type_alias", "variable", "macro"))

# Must stay in sync with FN and CL in lantern/viewer/viewer.js (enforced by tests).
VIEWER_FN_KINDS = frozenset(("function", "method", "constructor", "destructor", "function_template", "macro"))
VIEWER_CL_KINDS = frozenset((
    "class", "struct", "enum", "trait", "class_template", "type_alias", "namespace", "namespace_alias",
))

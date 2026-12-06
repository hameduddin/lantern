"""The records every indexer backend produces. The loader (lantern/load.py) writes them to SQLite.

Paths are relative to the project root, '/' separated. Lines and columns are 1-based, end column
exclusive, columns counted in characters (not bytes).
"""

from dataclasses import dataclass, field


@dataclass
class SymbolRec:
    key: str
    name: str
    qualified_name: str
    kind: str
    path: str
    start: tuple  # (line, col)
    end: tuple
    name_pos: tuple
    is_definition: bool
    parent_key: str = None
    display_name: str = None
    signature: str = None
    documentation: str = None


@dataclass(frozen=True)
class OccRec:
    key: str
    path: str
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    role: str  # definition, declaration, reference
    enclosing_key: str = None


@dataclass(frozen=True)
class RelRec:
    kind: str  # calls, uses, inherits, overrides, includes
    src_key: str = None
    dst_key: str = None
    src_path: str = None
    dst_path: str = None
    site_path: str = None
    site_line: int = None
    site_col: int = None


@dataclass(frozen=True)
class FactRec:
    kind: str
    value: str
    path: str = None
    line: int = None
    symbol_key: str = None
    source: str = None


@dataclass
class IndexData:
    indexer: str = ""
    symbols: dict = field(default_factory=dict)  # key -> SymbolRec (the chosen one)
    occurrences: set = field(default_factory=set)
    relationships: set = field(default_factory=set)
    paths: set = field(default_factory=set)  # files the backend saw
    warnings: list = field(default_factory=list)
    # (path, function key): [[start line, end line, kind, parent index or None, parts dict]], the
    # statements of each function body in source order
    statements: dict = field(default_factory=dict)
    facts: list = field(default_factory=list)  # list of FactRec emitted by backends

    def add_symbol(self, rec: SymbolRec):
        """Keep one record per key: a definition beats a declaration; otherwise the first seen."""
        old = self.symbols.get(rec.key)
        if old is None or (rec.is_definition and not old.is_definition):
            if old is not None:
                rec.documentation = rec.documentation or old.documentation
            self.symbols[rec.key] = rec
        elif old.documentation is None and rec.documentation:
            old.documentation = rec.documentation

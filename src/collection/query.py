"""Unified boolean query model for multi-source literature search.

A query is written once in a small boolean language and translated per source:

    ("nickel-based superalloy" OR "Ni-based superalloy" OR 镍基高温合金)
        AND (creep OR "heat treatment")
        NOT review

Supported syntax
- Terms: bare words, "quoted phrases" (ASCII or Chinese), Chinese runs.
- Operators: AND, OR, NOT (case-insensitive), parentheses.
- Implicit AND between adjacent terms is NOT supported; be explicit.

Translation is best-effort per source. Each translation returns the native query
string and a list of warnings describing anything that could not be expressed
faithfully, so the run report can record what each database actually searched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

# ---------------------------------------------------------------- AST


@dataclass
class Term:
    text: str
    phrase: bool = False


@dataclass
class Bool:
    op: str  # "AND" | "OR" | "NOT"
    args: list[Node] = field(default_factory=list)


Node = Term | Bool


class QuerySyntaxError(ValueError):
    pass


# ---------------------------------------------------------------- tokenizer

_TOKEN_RE = re.compile(
    r'\s*(?:(\()|(\))|"([^"]*)"|(AND|OR|NOT)\b|([^\s()"]+))',
    re.IGNORECASE,
)


def _tokenize(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m or m.end() == pos:
            raise QuerySyntaxError(f"cannot parse query near: {text[pos:pos + 20]!r}")
        pos = m.end()
        if m.group(1):
            tokens.append(("LP", "("))
        elif m.group(2):
            tokens.append(("RP", ")"))
        elif m.group(3) is not None:
            tokens.append(("PHRASE", m.group(3).strip()))
        elif m.group(4):
            tokens.append(("OP", m.group(4).upper()))
        elif m.group(5):
            tokens.append(("WORD", m.group(5)))
    return tokens


# ---------------------------------------------------------------- parser (recursive descent)
# expr    := and_expr ( OR and_expr )*
# and_expr:= unary ( AND unary )*
# unary   := NOT unary | primary
# primary := TERM | "(" expr ")"


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]):
        self.tokens = tokens
        self.i = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _take(self) -> tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise QuerySyntaxError("unexpected end of query")
        self.i += 1
        return tok

    def parse(self) -> Node:
        node = self._expr()
        if self._peek() is not None:
            raise QuerySyntaxError(f"unexpected token: {self._peek()[1]!r}")
        return node

    def _expr(self) -> Node:
        args = [self._and()]
        while self._peek() == ("OP", "OR"):
            self._take()
            args.append(self._and())
        return args[0] if len(args) == 1 else Bool("OR", args)

    def _and(self) -> Node:
        args = [self._unary()]
        while self._peek() == ("OP", "AND"):
            self._take()
            args.append(self._unary())
        return args[0] if len(args) == 1 else Bool("AND", args)

    def _unary(self) -> Node:
        if self._peek() == ("OP", "NOT"):
            self._take()
            return Bool("NOT", [self._unary()])
        return self._primary()

    def _primary(self) -> Node:
        kind, val = self._take()
        if kind == "LP":
            node = self._expr()
            if self._take()[0] != "RP":
                raise QuerySyntaxError("missing closing parenthesis")
            return node
        if kind == "PHRASE":
            if not val:
                raise QuerySyntaxError("empty phrase")
            return Term(val, phrase=True)
        if kind == "WORD":
            return Term(val, phrase=False)
        raise QuerySyntaxError(f"unexpected token: {val!r}")


def parse_query(text: str) -> Node:
    """Parse a boolean query string into an AST. Raises QuerySyntaxError."""
    if not text or not text.strip():
        raise QuerySyntaxError("empty query")
    return _Parser(_tokenize(text)).parse()


# ---------------------------------------------------------------- date / run filters


@dataclass
class SearchSpec:
    """A query plus the run-level filters every source must honour (or report)."""

    query: str
    year_from: int | None = None
    year_to: int | None = None
    max_results: int = 50

    def validate(self) -> None:
        parse_query(self.query)
        if self.year_from and self.year_to and self.year_from > self.year_to:
            raise ValueError("year_from must be <= year_to")
        if self.max_results is None or self.max_results <= 0:
            raise ValueError("max_results must be a positive integer")


# ---------------------------------------------------------------- per-source translators


@dataclass
class Translation:
    native: str
    warnings: list[str] = field(default_factory=list)


def _render(node: Node, leaf: Callable[[Term], str] = lambda t: f'"{t.text}"' if t.phrase else t.text) -> str:
    """Render the AST with AND/OR/NOT and minimal parentheses; `leaf` formats each term."""
    if isinstance(node, Term):
        return leaf(node)
    if node.op == "NOT":
        return f"NOT {_render(node.args[0], leaf)}"
    parts = []
    for arg in node.args:
        text = _render(arg, leaf)
        parts.append(f"({text})" if isinstance(arg, Bool) and arg.op not in ("NOT", node.op) else text)
    return f" {node.op} ".join(parts)


def translate_scopus(node: Node, warnings: list[str]) -> str:
    """Scopus: the whole expression is searched in title, abstract and keywords."""
    return f"TITLE-ABS-KEY({_render(node)})"


def translate_springer(node: Node, warnings: list[str]) -> str:
    """Springer Meta/OA: default search scope; NOT cannot be expressed and is dropped."""
    if _has_not(node):
        warnings.append("Springer query API does not support NOT here; exclusion terms were not sent to Springer")
    return _render(_drop_not(node))


def translate_arxiv(node: Node, warnings: list[str]) -> str:
    """arXiv: `all:` field prefix per term.

    Non-ASCII terms are sent unprefixed and quoted: arXiv's field index does not
    tokenise CJK text under `all:`, so `all:镍基` returns nothing reliably.
    """

    def leaf(t: Term) -> str:
        if t.text.isascii():
            return f'all:"{t.text}"' if t.phrase else f"all:{t.text}"
        warnings.append(f"arXiv cannot index non-ASCII term {t.text!r}; sent unprefixed")
        return f'"{t.text}"'

    return _render(node, leaf)


def _has_not(node: Node) -> bool:
    return isinstance(node, Bool) and (node.op == "NOT" or any(_has_not(a) for a in node.args))


def _drop_not(node: Node) -> Node:
    """Remove NOT subtrees (used where the source cannot express them)."""
    if isinstance(node, Term):
        return node
    kept = [_drop_not(a) for a in node.args if not (isinstance(a, Bool) and a.op == "NOT")]
    if not kept:
        return Term("")
    return kept[0] if len(kept) == 1 else Bool(node.op, kept)


TRANSLATORS = {
    "scopus": translate_scopus,
    "springer": translate_springer,
    "arxiv": translate_arxiv,
}


def translate(query: str, source: str) -> Translation:
    """Translate a boolean query for one source. Returns native string + warnings."""
    if source not in TRANSLATORS:
        raise ValueError(f"no translator for source: {source}")
    warnings: list[str] = []
    native = TRANSLATORS[source](parse_query(query), warnings)
    return Translation(native=native, warnings=warnings)
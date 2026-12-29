"""Math AST produced by the TeX / mhchem parsers and consumed by the typesetter."""
from __future__ import annotations

from dataclasses import dataclass, field


class MNode:
    pass


@dataclass
class MChar(MNode):
    ch: str
    cls: str = "ord"  # ord | op | bin | rel | open | close | punct | inner
    roman: bool = False


@dataclass
class MList(MNode):
    items: list[MNode] = field(default_factory=list)


@dataclass
class MScripts(MNode):
    base: MNode | None
    sub: MNode | None = None
    sup: MNode | None = None


@dataclass
class MFrac(MNode):
    num: MNode
    den: MNode
    bar: bool = True
    force: str | None = None  # "D" (\dfrac) | "T" (\tfrac) | None
    delims: tuple[str, str] | None = None  # for \binom


@dataclass
class MSqrt(MNode):
    body: MNode
    index: MNode | None = None


@dataclass
class MAccent(MNode):
    kind: str  # bar | overline | hat | vec | dot | ddot | tilde | underline | check
    body: MNode


@dataclass
class MText(MNode):
    text: str


@dataclass
class MSpace(MNode):
    em: float


@dataclass
class MLeftRight(MNode):
    left: str
    body: MNode
    right: str
    mids: list[str] = field(default_factory=list)  # \middle delimiters; then body = MList of len(mids)+1 segments


@dataclass
class MBigOp(MNode):
    ch: str
    limits: bool | None = None


@dataclass
class MFunc(MNode):
    name: str
    limits: bool = False


@dataclass
class MMatrix(MNode):
    rows: list[list[MNode]]
    left: str = ""
    right: str = ""
    align: str = "c"  # c | l (cases) | rl (aligned)


@dataclass
class MStyle(MNode):
    level: str  # D | T | S | SS


@dataclass
class MArrow(MNode):
    kind: str  # -> | <- | <-> | <=> | <=>> | <<=> | <--> | =>
    above: MNode | None = None
    below: MNode | None = None


@dataclass
class MStack(MNode):
    """\\overset / \\underset / \\stackrel."""

    base: MNode
    over: MNode | None = None
    under: MNode | None = None


@dataclass
class MBoxed(MNode):
    body: MNode


@dataclass
class MVArrow(MNode):
    """Chemistry gas (up) / precipitate (down) arrow."""

    up: bool = True

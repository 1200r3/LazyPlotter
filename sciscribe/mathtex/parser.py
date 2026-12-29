"""A forgiving parser for the LaTeX math subset used in STEM lab reports."""
from __future__ import annotations

from .ast import (
    MAccent,
    MArrow,
    MBigOp,
    MBoxed,
    MChar,
    MFrac,
    MFunc,
    MLeftRight,
    MList,
    MMatrix,
    MNode,
    MScripts,
    MSpace,
    MSqrt,
    MStack,
    MStyle,
    MText,
)


class MathSyntaxError(ValueError):
    pass


GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ϵ", "varepsilon": "ε", "zeta": "ζ",
    "eta": "η", "theta": "θ", "vartheta": "θ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "pi": "π", "varpi": "π", "rho": "ρ", "varrho": "ρ", "sigma": "σ", "varsigma": "σ", "tau": "τ",
    "upsilon": "υ", "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ",
    "Upsilon": "Υ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}

SYMBOLS: dict[str, tuple[str, str]] = {
    # ordinary
    "infty": ("∞", "ord"), "partial": ("∂", "ord"), "nabla": ("∇", "ord"), "angle": ("∠", "ord"),
    "degree": ("°", "ord"), "prime": ("′", "ord"), "ell": ("l", "ord"), "triangle": ("Δ", "ord"),
    "ominus": ("⊖", "bin"), "oplus": ("⊕", "bin"), "circ": ("∘", "bin"), "bullet": ("·", "bin"),
    "ldots": ("…", "inner"), "dots": ("…", "inner"), "cdots": ("···", "inner"),
    "%": ("%", "ord"), "#": ("#", "ord"), "&": ("&", "ord"), "$": ("$", "ord"), "_": ("_", "ord"),
    "{": ("{", "open"), "}": ("}", "close"), "lbrace": ("{", "open"), "rbrace": ("}", "close"),
    "langle": ("⟨", "open"), "rangle": ("⟩", "close"), "|": ("‖", "ord"), "vert": ("|", "ord"),
    "Vert": ("‖", "ord"), "backslash": ("\\", "ord"), "celsius": ("℃", "ord"), "permil": ("‰", "ord"),
    # binary
    "pm": ("±", "bin"), "mp": ("∓", "bin"), "times": ("×", "bin"), "div": ("÷", "bin"), "cdot": ("·", "bin"),
    "ast": ("*", "bin"), "star": ("*", "bin"), "setminus": ("\\", "bin"),
    # relations
    "approx": ("≈", "rel"), "neq": ("≠", "rel"), "ne": ("≠", "rel"), "leq": ("≤", "rel"), "le": ("≤", "rel"),
    "geq": ("≥", "rel"), "ge": ("≥", "rel"), "equiv": ("≡", "rel"), "propto": ("∝", "rel"), "sim": ("∼", "rel"),
    "simeq": ("≈", "rel"), "ll": ("≪", "rel"), "gg": ("≫", "rel"), "in": ("∈", "rel"), "notin": ("∉", "rel"),
    "perp": ("⊥", "rel"), "parallel": ("∥", "rel"), "therefore": ("∴", "rel"), "because": ("∵", "rel"),
    "to": ("→", "rel"), "rightarrow": ("→", "rel"), "longrightarrow": ("→", "rel"), "leftarrow": ("←", "rel"),
    "gets": ("←", "rel"), "leftrightarrow": ("↔", "rel"), "Rightarrow": ("⇒", "rel"),
    "Leftrightarrow": ("⇔", "rel"), "iff": ("⇔", "rel"), "implies": ("⇒", "rel"),
    "rightleftharpoons": ("⇌", "rel"), "leftrightharpoons": ("⇋", "rel"),
    "uparrow": ("↑", "rel"), "downarrow": ("↓", "rel"), "mid": ("|", "rel"),
}

FUNCS = {"sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh",
         "ln", "log", "lg", "exp", "det", "dim", "ker", "max", "min", "sup", "inf", "lim", "arg", "deg",
         "gcd", "Pr", "mod", "Re", "Im", "sgn"}
LIMIT_FUNCS = {"lim", "max", "min", "sup", "inf", "det", "gcd", "Pr"}
BIGOPS = {"sum": "∑", "prod": "∏", "int": "∫", "oint": "∮", "iint": "∫∫", "iiint": "∫∫∫"}
ACCENTS = {"bar": "bar", "overline": "overline", "hat": "hat", "widehat": "hat", "vec": "vec",
           "overrightarrow": "vec", "dot": "dot", "ddot": "ddot", "tilde": "tilde", "widetilde": "tilde",
           "underline": "underline", "check": "check", "cancel": "cancel", "bcancel": "bcancel",
           "xcancel": "xcancel", "underbrace": "underbrace", "overbrace": "overbrace"}
TEXT_CMDS = {"text", "textrm", "operatorname", "mbox", "textbf", "textit", "textup", "mathsf",
             "mathtt", "textnormal", "unit"}
TRANSPARENT = {"mathit", "mathbf", "boldsymbol", "bm", "mathbb", "mathcal", "mathscr", "mathfrak", "displaylimits",
               "mathrm"}  # \mathrm{m/s^2}: math mode (scripts and commands work), one handwriting font anyway
SPACES = {",": 3 / 18, ":": 4 / 18, ">": 4 / 18, ";": 5 / 18, "!": -3 / 18, " ": 0.3, "quad": 1.0,
          "qquad": 2.0, "enspace": 0.5, "thinspace": 3 / 18, "medspace": 4 / 18, "thickspace": 5 / 18,
          "negthinspace": -3 / 18}
STYLES = {"displaystyle": "D", "textstyle": "T", "scriptstyle": "S", "scriptscriptstyle": "SS"}
SIZE_IGNORED = {"big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr", "left.", "nolimits"}
DELIMS = {"(": "(", ")": ")", "[": "[", "]": "]", "\\{": "{", "\\}": "}", "|": "|", "\\|": "‖", ".": "",
          "\\langle": "⟨", "\\rangle": "⟩", "\\lbrace": "{", "\\rbrace": "}", "\\vert": "|", "\\Vert": "‖",
          "\\lvert": "|", "\\rvert": "|", "<": "⟨", ">": "⟩", "/": "/"}
MATRIX_ENVS = {"matrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"),
               "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"), "smallmatrix": ("", ""), "array": ("", ""),
               "cases": ("{", ""), "aligned": ("", ""), "align": ("", ""), "align*": ("", ""),
               "gathered": ("", ""), "split": ("", "")}

CHAR_CLASS = {}
for _c in "+-−*∗±∓×÷·∘⊕⊖":  # "−" too: char_node() turns "-" into U+2212 before the lookup
    CHAR_CLASS[_c] = "bin"
for _c in "=<>≈≠≤≥≡∝∼≪≫∈∉→←↔⇒⇔⇌⇋↑↓:⊥∥∴∵":
    CHAR_CLASS[_c] = "rel"
for _c in "([{⟨":
    CHAR_CLASS[_c] = "open"
for _c in ")]}⟩":
    CHAR_CLASS[_c] = "close"
for _c in ",;":
    CHAR_CLASS[_c] = "punct"

# QA3-2: everyday secondary-school / first-year commands (sets, logic, relations, arrows, delimiters ...).
# Kept in their own block; the entries for \ell, \setminus and \simeq supersede the ones above.
SYMBOLS.update({
    "cap": ("∩", "bin"), "cup": ("∪", "bin"), "setminus": ("∖", "bin"), "smallsetminus": ("∖", "bin"),
    "subset": ("⊂", "rel"), "supset": ("⊃", "rel"), "subseteq": ("⊆", "rel"), "supseteq": ("⊇", "rel"),
    "subsetneq": ("⊊", "rel"), "supsetneq": ("⊋", "rel"), "nsubseteq": ("⊈", "rel"), "nsupseteq": ("⊉", "rel"),
    "emptyset": ("∅", "ord"), "varnothing": ("∅", "ord"), "complement": ("∁", "ord"), "ni": ("∋", "rel"),
    "owns": ("∋", "rel"), "nmid": ("∤", "rel"),
    "forall": ("∀", "ord"), "exists": ("∃", "ord"), "nexists": ("∄", "ord"), "neg": ("¬", "ord"),
    "lnot": ("¬", "ord"), "land": ("∧", "bin"), "wedge": ("∧", "bin"), "lor": ("∨", "bin"), "vee": ("∨", "bin"),
    "top": ("⊤", "ord"), "bot": ("⊥", "ord"), "vdash": ("⊢", "rel"), "impliedby": ("⇐", "rel"),
    "cong": ("≅", "rel"), "simeq": ("≃", "rel"), "ncong": ("≇", "rel"), "nsim": ("≁", "rel"),
    "leqslant": ("⩽", "rel"), "geqslant": ("⩾", "rel"), "leqq": ("≦", "rel"), "geqq": ("≧", "rel"),
    "lt": ("<", "rel"), "gt": (">", "rel"), "nless": ("≮", "rel"), "ngtr": ("≯", "rel"), "nleq": ("≰", "rel"),
    "ngeq": ("≱", "rel"), "nleqslant": ("≰", "rel"), "ngeqslant": ("≱", "rel"), "prec": ("≺", "rel"),
    "succ": ("≻", "rel"), "nparallel": ("∦", "rel"), "doteq": ("≐", "rel"), "triangleq": ("≜", "rel"),
    "Leftarrow": ("⇐", "rel"), "longleftarrow": ("←", "rel"), "longleftrightarrow": ("↔", "rel"),
    "Longrightarrow": ("⇒", "rel"), "Longleftarrow": ("⇐", "rel"), "Longleftrightarrow": ("⇔", "rel"),
    "mapsto": ("↦", "rel"), "longmapsto": ("↦", "rel"), "nearrow": ("↗", "rel"), "searrow": ("↘", "rel"),
    "nwarrow": ("↖", "rel"), "swarrow": ("↙", "rel"), "updownarrow": ("↕", "rel"), "Uparrow": ("⇑", "rel"),
    "Downarrow": ("⇓", "rel"),
    "hbar": ("ħ", "ord"), "ell": ("ℓ", "ord"), "aleph": ("ℵ", "ord"), "wp": ("℘", "ord"),
    "dagger": ("†", "bin"), "ddagger": ("‡", "bin"), "diamond": ("⋄", "bin"), "square": ("□", "ord"),
    "Box": ("□", "ord"), "measuredangle": ("∡", "ord"), "otimes": ("⊗", "bin"), "odot": ("⊙", "bin"),
    "frown": ("⌢", "rel"), "smile": ("⌣", "rel"), "colon": (":", "punct"),
    "lfloor": ("⌊", "open"), "rfloor": ("⌋", "close"), "lceil": ("⌈", "open"), "rceil": ("⌉", "close"),
    "lvert": ("|", "open"), "rvert": ("|", "close"), "lVert": ("‖", "open"), "rVert": ("‖", "close"),
    "lbrack": ("[", "open"), "rbrack": ("]", "close"),
    "vdots": ("⋮", "ord"), "ddots": ("⋱", "inner"), "dotsc": ("…", "inner"), "dotso": ("…", "inner"),
})
CMD_ALIASES = {"dotsb": "cdots", "dotsm": "cdots", "dotsi": "cdots"}  # drawn exactly like the target
SYMBOLS.update({"qed": ("□", "ord"), "QED": ("□", "ord"), "blacksquare": ("■", "ord"),  # QA4: proofs, ticks
                "checkmark": ("✓", "ord")})
GREEK.update({"varkappa": "κ", "digamma": "ϝ", "varGamma": "Γ", "varDelta": "Δ", "varTheta": "Θ",
              "varLambda": "Λ", "varXi": "Ξ", "varPi": "Π", "varSigma": "Σ", "varUpsilon": "Υ", "varPhi": "Φ",
              "varPsi": "Ψ", "varOmega": "Ω"})
BIGOPS.update({"bigcap": "⋂", "bigcup": "⋃"})
DELIMS.update({"\\lfloor": "⌊", "\\rfloor": "⌋", "\\lceil": "⌈", "\\rceil": "⌉", "\\lVert": "‖", "\\rVert": "‖",
               "\\lbrack": "[", "\\rbrack": "]"})
for _c in "∩∪∖∧∨⊗⊙⋄†‡":
    CHAR_CLASS[_c] = "bin"
for _c in "⊂⊃⊆⊇⊊⊋⊄⊅⊈⊉∋∌∣∤⊢≅≃≇≁≉≢≐≜⩽⩾≦≧≮≯≰≱≺≻∦⇐↦↗↘↖↙↕⇑⇓⌢⌣":
    CHAR_CLASS[_c] = "rel"
for _c in "⌈⌊":
    CHAR_CLASS[_c] = "open"
for _c in "⌉⌋":
    CHAR_CLASS[_c] = "close"
# \not X: the precomposed negation; anything else keeps X with a slash through it
NEGATED = {"=": "≠", "∈": "∉", "⊂": "⊄", "⊃": "⊅", "⊆": "⊈", "⊇": "⊉", "≡": "≢", "∼": "≁", "≈": "≉", "≅": "≇",
           "<": "≮", ">": "≯", "≤": "≰", "≥": "≱", "⩽": "≰", "⩾": "≱", "|": "∤", "∣": "∤", "∥": "∦", "∋": "∌",
           "∃": "∄"}
BLACKBOARD = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ"}  # \mathbb: handwritten double-struck sets


SYM_PUA_BASE = 0x100000  # supplementary private use area B: one character per \sym{name} database symbol
_SYM_KEYS: list[str] = []


def sym_char(name: str) -> str | None:
    """``\\sym{name}`` -> one character that draws it, or None for an unknown name.

    A STEM-symbol database entry (``resistor`` / ``@resistor``, ``benzene`` ...) gets a private-use alias
    of its glyph in the symbol set (the multi-letter key used to be drawn letter by letter as
    "@benzene", MATH-QA); a SCI-020 structure name (``aspirin``, ``苯酚``) draws the skeletal formula."""
    from ..fonts.glyph import Glyph
    from ..fonts.symbols import load_symbol_table, symbol_set

    name = name.strip()
    if len(name) == 1:
        return name
    key = name if name.startswith("@") else "@" + name
    gs = symbol_set()
    g = gs.get(key)
    if g is not None:
        if not _SYM_KEYS:
            _SYM_KEYS.extend(load_symbol_table()["symbols"])
        ch = chr(SYM_PUA_BASE + _SYM_KEYS.index(key))
        if gs.get(ch) is None:
            gs.add(Glyph(ch, g.advance, g.strokes, script="symbol", source=g.source, meta=dict(g.meta, key=key)))
        return ch
    from ..chemistry.skeletal import ALIASES, NAMED, struct_char

    bare = key[1:].strip()
    if bare in ALIASES or bare.lower().replace(" ", "_").replace("-", "_") in NAMED:
        return struct_char(bare)
    return None


def char_node(ch: str) -> MChar:
    if ch == "-":
        ch = "−"
    return MChar(ch, CHAR_CLASS.get(ch, "ord"))


class TexParser:
    def __init__(self, src: str):
        self.s = src
        self.i = 0
        self.warnings: list[str] = []

    # ----------------------------------------------------------- scanning
    def eof(self) -> bool:
        self.skip_ws()
        return self.i >= len(self.s)

    def skip_ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i] in " \t\n\r":
            self.i += 1

    def peek(self) -> str:
        self.skip_ws()
        return self.s[self.i] if self.i < len(self.s) else ""

    def peek_command(self) -> str | None:
        self.skip_ws()
        if self.i < len(self.s) and self.s[self.i] == "\\":
            j = self.i + 1
            if j < len(self.s) and self.s[j].isalpha():
                k = j
                while k < len(self.s) and self.s[k].isalpha():
                    k += 1
                return self.s[j:k]
            return self.s[j:j + 1]
        return None

    def read_command(self) -> str:
        name = self.peek_command()
        if name is None:
            raise MathSyntaxError(f"expected a command at {self.i}")
        self.i += 1 + len(name)
        return name

    def expect(self, ch: str) -> None:
        if self.peek() != ch:
            raise MathSyntaxError(f"expected {ch!r} at position {self.i} in {self.s!r}")
        self.i += 1

    def read_raw_group(self) -> str:
        """Read a balanced {...} group verbatim (used by \\text and \\ce)."""
        self.expect("{")
        depth = 1
        start = self.i
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == "\\":
                self.i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    out = self.s[start:self.i]
                    self.i += 1
                    return out
            self.i += 1
        raise MathSyntaxError(f"unbalanced braces in {self.s!r}")

    def read_optional(self) -> str | None:
        if self.peek() != "[":
            return None
        self.i += 1
        depth = 0
        start = self.i
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == "\\":
                self.i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            elif c == "]" and depth == 0:
                out = self.s[start:self.i]
                self.i += 1
                return out
            self.i += 1
        raise MathSyntaxError(f"unclosed [ in {self.s!r}")

    def read_env_name(self) -> str:
        return self.read_raw_group().strip()

    # ------------------------------------------------------------ grammar
    def parse(self) -> MList:
        lst = self.parse_list(stop_chars="", stop_cmds=())
        if self.i < len(self.s):
            raise MathSyntaxError(f"unexpected {self.s[self.i]!r} at {self.i} in {self.s!r}")
        return lst

    def parse_list(self, stop_chars: str = "}", stop_cmds: tuple = ()) -> MList:
        items: list[MNode] = []
        while True:
            c = self.peek()
            if c == "":
                break
            if c in stop_chars:
                break
            cmd = self.peek_command()
            if cmd is not None and cmd in stop_cmds:
                break
            if c in "^_":
                self.i += 1
                arg = self.parse_arg()
                base = items.pop() if items else None
                if isinstance(base, MScripts) and ((c == "^" and base.sup is None) or (c == "_" and base.sub is None)):
                    if c == "^":
                        base.sup = arg
                    else:
                        base.sub = arg
                    items.append(base)
                else:
                    items.append(MScripts(base, arg if c == "_" else None, arg if c == "^" else None))
                continue
            if c == "'":
                primes = ""
                while self.peek() == "'":
                    self.i += 1
                    primes += "′"
                base = items.pop() if items else None
                sup = MList([MChar(p) for p in primes])
                if isinstance(base, MScripts) and base.sup is None:
                    base.sup = sup
                    items.append(base)
                else:
                    items.append(MScripts(base, None, sup))
                continue
            node = self.parse_atom()
            if node is not None:
                items.append(node)
        return MList(items)

    def parse_arg(self) -> MNode:
        c = self.peek()
        if c == "{":
            self.i += 1
            lst = self.parse_list("}")
            self.expect("}")
            return lst
        if c == "":
            raise MathSyntaxError(f"missing argument at end of {self.s!r}")
        node = self.parse_atom()
        return node if node is not None else MList([])

    def parse_atom(self) -> MNode | None:
        c = self.peek()
        if c == "{":
            self.i += 1
            lst = self.parse_list("}")
            self.expect("}")
            return lst
        if c == "\\":
            return self.parse_command()
        if c == "~":
            self.i += 1
            return MSpace(0.3)
        if c in "}&":
            raise MathSyntaxError(f"unexpected {c!r} at {self.i} in {self.s!r}")
        self.i += 1
        return char_node(c)

    def parse_command(self) -> MNode | None:
        name = self.read_command()
        name = CMD_ALIASES.get(name, name)
        if name in GREEK:
            return MChar(GREEK[name], "ord")
        if name in SYMBOLS:
            ch, cls = SYMBOLS[name]
            if len(ch) > 1 and name == "cdots":
                return MList([MChar("·", "ord"), MChar("·", "ord"), MChar("·", "ord")])
            return MChar(ch, cls)
        if name in SPACES:
            return MSpace(SPACES[name])
        if name in STYLES:
            return MStyle(STYLES[name])
        if name in ("frac", "dfrac", "tfrac", "cfrac"):
            num = self.parse_arg()
            den = self.parse_arg()
            return MFrac(num, den, True, {"dfrac": "D", "tfrac": "T"}.get(name))
        if name in ("binom", "dbinom", "tbinom"):
            num = self.parse_arg()
            den = self.parse_arg()
            return MFrac(num, den, False, None, ("(", ")"))
        if name == "sqrt":
            idx = self.read_optional()
            body = self.parse_arg()
            index = TexParser(idx).parse() if idx else None
            return MSqrt(body, index)
        if name in ACCENTS:
            return MAccent(ACCENTS[name], self.parse_arg())
        if name in TEXT_CMDS:
            return MText(self.read_raw_group() if self.peek() == "{" else self._single_char())
        if name == "mathbb":  # ℝ ℕ ℤ ℚ ℂ get the handwritten double stroke, other letters stay plain
            arg = self.parse_arg()
            for it in (arg.items if isinstance(arg, MList) else [arg]):
                if isinstance(it, MChar) and it.ch in BLACKBOARD:
                    it.ch = BLACKBOARD[it.ch]
            return arg
        if name == "pmod":  # amsmath: \mkern8mu (mod\mkern6mu n)
            return MList([MSpace(8 / 18), MChar("(", "open"), MText("mod"), MSpace(6 / 18), self.parse_arg(),
                          MChar(")", "close")])
        if name in ("SI", "qty"):  # QA4 siunitx: \SI[opts]{9.8}{m/s^2} = number, thin space, unit (math mode: ^2 works)
            self.read_optional()
            num = self.parse_arg()
            return MList([num, MSpace(3 / 18), self.parse_arg()])
        if name == "si":  # \si[opts]{mol/L}
            self.read_optional()
            return self.parse_arg()
        if name == "bmod":
            return MChar("mod", "bin")
        if name == "middle":  # outside \left ... \right: just the delimiter
            d = self.parse_delim()
            return MChar(d, "ord") if d else None
        if name in TRANSPARENT:
            return self.parse_arg() if name != "displaylimits" else None
        if name in BIGOPS:
            limits = None
            nxt = self.peek_command()
            if nxt in ("limits", "nolimits"):
                self.read_command()
                limits = nxt == "limits"
            ops = BIGOPS[name]
            if len(ops) > 1:
                return MList([MBigOp(o, limits) for o in ops])
            return MBigOp(ops, limits)
        if name in FUNCS:
            limits = name in LIMIT_FUNCS
            nxt = self.peek_command()
            if nxt in ("limits", "nolimits"):
                self.read_command()
                limits = nxt == "limits"
            return MFunc(name, limits)
        if name == "left":
            return self.parse_left_right()
        if name == "right":
            raise MathSyntaxError(r"\right without matching \left")
        if name == "begin":
            return self.parse_env()
        if name in ("overset", "stackrel"):
            over = self.parse_arg()
            base = self.parse_arg()
            return condition_arrow(base, over=over) or MStack(base, over=over)
        if name == "underset":
            under = self.parse_arg()
            base = self.parse_arg()
            return condition_arrow(base, under=under) or MStack(base, under=under)
        if name in ("xrightarrow", "xleftarrow", "xleftrightarrow", "xrightleftharpoons"):
            below = self.read_optional()
            above = self.parse_arg()
            kind = {"xrightarrow": "->", "xleftarrow": "<-", "xleftrightarrow": "<->",
                    "xrightleftharpoons": "<=>"}[name]
            return MArrow(kind, above, TexParser(below).parse() if below else None)
        if name in ("xlongequal", "xlongrightarrow", "xlongleftarrow", "xlongleftrightarrow", "xRightarrow",
                    "xLongrightarrow"):  # QA3-3: extarrows / mathtools stretchy arrows, \xlongequal[below]{above}
            below = self.read_optional()
            above = self.parse_arg()
            kind = {"xlongequal": "=", "xlongrightarrow": "->", "xlongleftarrow": "<-", "xlongleftrightarrow": "<->",
                    "xRightarrow": "=>", "xLongrightarrow": "=>"}[name]
            return MArrow(kind, above, TexParser(below).parse() if below else None)
        if name == "boxed":
            return MBoxed(self.parse_arg())
        if name in ("sym", "symbol"):
            key = self.read_raw_group().strip()
            ch = sym_char(key)
            if ch is None:  # never guessed letter by letter: the TeX source, with a warning
                self.warnings.append(f"unknown symbol \\sym{{{key}}} (not in the symbol database); drawn verbatim")
                return MText("\\sym{" + key + "}")
            return MChar(ch, "ord")
        if name == "struct":  # SCI-020 skeletal formula, drawn by sciscribe.chemistry.skeletal
            from ..chemistry.skeletal import struct_char

            return MChar(struct_char(self.read_raw_group()), "ord")
        if name == "pu":  # mhchem physical units: upright text, spaces kept
            return MText(self.read_raw_group().replace("~", " "))
        if name == "ce":
            from .chem import parse_ce

            return parse_ce(self.read_raw_group())
        if name in SIZE_IGNORED or name in ("limits", "nolimits", "label", "nonumber", "notag", "tag"):
            if name == "tag" and self.peek() == "*":
                self.i += 1
            if name in ("label", "tag"):
                self.read_raw_group()
            return None
        if name in ("color", "textcolor"):
            self.read_raw_group()
            return self.parse_arg() if name == "textcolor" else None
        if name == "mathrm" or name == "rm":
            return None
        if name == "not":
            nxt = self.parse_atom()
            if isinstance(nxt, MChar) and nxt.ch in NEGATED:
                return MChar(NEGATED[nxt.ch], "rel")
            if nxt is None:
                return None
            # no precomposed glyph: slash through it (never silently drop the negation), rel spacing kept
            sp = [MSpace(5 / 18)] if isinstance(nxt, MChar) and nxt.cls == "rel" else []
            return MList(sp + [MAccent("cancel", nxt)] + sp)
        if name == "\\":
            return MSpace(0.5)  # line break inside inline math: just a space
        if len(name) == 1 and not name.isalpha():
            return char_node(name)
        self.warnings.append(f"unknown command \\{name} rendered literally")
        return MText("\\" + name)

    def _single_char(self) -> str:
        c = self.peek()
        self.i += 1
        return c

    def parse_delim(self) -> str:
        c = self.peek()
        if c == "\\":
            name = self.read_command()
            key = "\\" + name
            if key in DELIMS:
                return DELIMS[key]
            if name in ("{", "}", "|"):
                return {"{": "{", "}": "}", "|": "‖"}[name]
            raise MathSyntaxError(f"unknown delimiter \\{name}")
        self.i += 1
        if c in DELIMS:
            return DELIMS[c]
        raise MathSyntaxError(f"unknown delimiter {c!r}")

    def parse_left_right(self) -> MNode:
        left = self.parse_delim()
        body = self.parse_list(stop_chars="", stop_cmds=("right", "middle"))
        segs, mids = [body], []
        while self.peek_command() == "middle":  # \left\{ x \middle| x > 0 \right\}
            self.read_command()
            mids.append(self.parse_delim())
            segs.append(self.parse_list(stop_chars="", stop_cmds=("right", "middle")))
        if self.peek_command() != "right":
            raise MathSyntaxError(r"\left without matching \right")
        self.read_command()
        right = self.parse_delim()
        if mids:  # body = one MList per segment, mids = the delimiters between them
            return MLeftRight(left, MList(segs), right, mids)
        return MLeftRight(left, body, right)

    def parse_env(self) -> MNode:
        env = self.read_env_name()
        if env not in MATRIX_ENVS:
            raise MathSyntaxError(f"unsupported environment {env!r}")
        if env == "array":
            self.read_raw_group()  # column spec
        left, right = MATRIX_ENVS[env]
        rows: list[list[MNode]] = [[]]
        is_align = env in ("aligned", "align", "align*", "split")
        while True:
            cell = self.parse_list(stop_chars="&", stop_cmds=("\\", "end"))
            if is_align and len(rows[-1]) % 2 == 1:
                cell.items.insert(0, MList([]))  # empty ord before '&=' keeps TeX's thick relation space
            rows[-1].append(cell)
            c = self.peek()
            if c == "&":
                self.i += 1
                continue
            cmd = self.peek_command()
            if cmd == "\\":
                self.read_command()
                self.read_optional()
                rows.append([])
                continue
            if cmd == "end":
                self.read_command()
                end = self.read_env_name()
                if end != env:
                    raise MathSyntaxError(f"\\begin{{{env}}} closed by \\end{{{end}}}")
                break
            raise MathSyntaxError(f"unterminated environment {env!r}")
        rows = [r for r in rows if not (len(r) == 1 and isinstance(r[0], MList) and not r[0].items)]
        align = "l" if env == "cases" else ("rl" if env in ("aligned", "align", "align*", "split") else "c")
        return MMatrix(rows, left, right, align)


def parse_tex(src: str) -> tuple[MList, list[str]]:
    p = TexParser(src)
    lst = p.parse()
    return lst, p.warnings


# QA3: \overset{点燃}{=}, \overset{\triangle}{=}, \stackrel{催化剂}{\longrightarrow} - the reaction-condition idioms of
# Chinese textbooks - become the same stretchy arrow as \xlongequal / \xrightarrow (hanzi conditions written large,
# the arrow as long as its condition).  "=" only with a condition (hanzi, or a heat mark), so \overset{def}{=} stays.
STACK_ARROWS = {"→": "->", "⟶": "->", "←": "<-", "⟵": "<-", "↔": "<->", "⟷": "<->", "⇌": "<=>", "⇒": "=>",
                "⟹": "=>"}
HEAT_MARKS = frozenset("Δ△∆")


def _is_condition(node) -> bool:
    """A reaction condition: it contains a hanzi or is a heat mark (Δ / \\triangle)."""
    if isinstance(node, MChar):
        return node.ch in HEAT_MARKS or any("\u4e00" <= c <= "\u9fff" for c in node.ch)
    if isinstance(node, MText):
        return any("\u4e00" <= c <= "\u9fff" for c in node.text)
    if isinstance(node, MList):
        return any(_is_condition(i) for i in node.items)
    return False


def condition_arrow(base, over=None, under=None):
    """The MArrow for a stacked reaction condition, or None when this is an ordinary \\overset / \\underset."""
    b = base.items[0] if isinstance(base, MList) and len(base.items) == 1 else base
    if isinstance(b, MArrow):  # \overset{高温}{\underset{催化剂}{=}}: fill the free side
        if (over is not None and b.above is None) or (under is not None and b.below is None):
            return MArrow(b.kind, over if over is not None else b.above, under if under is not None else b.below)
        return None
    if not isinstance(b, MChar):
        return None
    cond = over if over is not None else under
    if b.ch in STACK_ARROWS:
        kind = STACK_ARROWS[b.ch]
    elif b.ch == "=" and _is_condition(cond):
        kind = "="
    else:
        return None
    return MArrow(kind, over, under)

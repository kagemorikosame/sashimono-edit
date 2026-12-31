"""HLSL から移した本文の、GLSL 4.20 からの書き方を 4.10 の形へ直す（#678）

macOS の OpenGL は 4.1 までで、新しい書き方を許す拡張も無い 台本でよく出る次の書き方を直す

- 同じ成分の繰り返し（``x.xxx``） スカラーに使えるのは 4.20 から 数はそのまま型の関数で包み、
  ほかは型ごとに重ねた関数の呼び出しにして、型を調べずに GLSL に選ばせる
- 波かっこの初期値（``float w[2] = {…}``） 型の関数の形にする
- 関数の中の ``const`` 配列の長さに使わない物は外す 4.10 は計算した値を入れられない
- 整数の値の ``return``（``float f() { return 1; }``） 返す型の関数で包む 読み替えは 4.20 から
- 行の終わりの ``\\`` で続けた行 1 行につなぐ

使うのは、直す前の本文を GLSL 4.30 でも 4.10 でも組めなかった時だけ（``engine.render`` の
``script_shader``） 今まで描けていた機械の絵には触れない

文字の並びではなく字句に分けて読む 空白・改行はどこにでも置けるので、文字で左の式をたどると
``c .xxxx`` や ``return (a) .xxx`` を読み違える

**安全と決められない所は変えずに残す** 残せば GLSL の誤りとして互換性レポートに残るが、間違って
直すと、組めて違う絵が黙って出る マクロは特に、名前 1 つの後ろの ``.xxxx`` が、開いた式の終わりの
項にだけ掛かる事がある（#680 の審査）
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sashimono.core.identifiers import unused_name

__all__ = ["plain_glsl"]

_TOKEN = re.compile(
    r"(?P<directive>^[ \t]*\#[^\n]*)"
    # 1.xxxx は 1 の成分の読み 点の後ろが名前なら、点を数に入れない
    r"|(?P<number>0[xX][0-9a-fA-F]+[uU]?|(?:\d+\.\d*|\.\d+|\d+)[eE][+-]?\d+"
    r"|\d+\.\d+|\d+\.(?![A-Za-z_])|\.\d+|\d+[uU]?)"
    r"|(?P<name>[A-Za-z_]\w*)"
    r"|(?P<mark>[^\s\w])",
    re.M,
)
_DEFINE = re.compile(r"[ \t]*#[ \t]*define[ \t]+(\w+)(\([^)]*\))?")
_REPEAT = re.compile(r"x{2,4}|r{2,4}")
_VALUE_TYPES = frozenset(
    (
        "float",
        "int",
        "uint",
        "bool",
        *(f"{p}vec{n}" for p in ("", "i", "u", "b") for n in (2, 3, 4)),
    )
)
#: 後ろの括弧が呼び出しではない語 ``return (a).xxx`` の ``return`` を関数の名前と取り違えない
_KEYWORDS = frozenset(("return", "else", "if", "case", "switch", "const", "discard", "default"))
_CLOSING = {"(": ")", "[": "]", "{": "}"}


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str
    text: str
    start: int
    end: int


@dataclass(slots=True)
class _Code:
    """字句の並び 括弧の相手と、どの関数の中かを添える"""

    text: str
    tokens: list[_Token] = field(default_factory=list)
    pairs: dict[int, int] = field(default_factory=dict)
    #: 入っている関数の番号 関数の外は -1（:func:`_mark_functions`）
    functions: list[int] = field(default_factory=list)
    #: 定数の式しか置けない所の字句
    constant: set[int] = field(default_factory=set)

    def is_mark(self, at: int, mark: str) -> bool:
        return 0 <= at < len(self.tokens) and self.tokens[at].text == mark

    def is_name(self, at: int) -> bool:
        return 0 <= at < len(self.tokens) and self.tokens[at].kind == "name"


@dataclass(frozen=True, slots=True)
class _Macros:
    """置き換えの名前と、その中身"""

    #: 中身に出てくる名前 同じ名前を 2 度決めていれば両方の分
    names: dict[str, frozenset[str]]
    #: 後ろの ``.xxxx`` が中身の全部に掛かる物 ``a + b`` の後ろの ``.xxxx`` は b にだけ掛かるので、
    #: 呼び出しで包むと値が変わる
    whole: frozenset[str]
    #: 括弧の数が合わない中身がある 開いた後の括弧の相手が、読んだ物と違う
    broken: bool

    def reached(self, names: set[str]) -> set[str]:
        """``names`` と、そこからマクロをたどって出てくる名前"""
        found = set(names)
        waiting = list(names)
        while waiting:
            for name in self.names.get(waiting.pop(), ()):
                if name not in found:
                    found.add(name)
                    waiting.append(name)
        return found


def plain_glsl(text: str, around: str = "") -> str:
    """4.10 の書き方へ直した本文 足す関数の宣言は頭に付ける 直せなければ ``text`` のまま

    ``around`` は ``text`` の前後に付く本文 直さないが、そこで使う名前は足す関数に使わない
    """
    # 続きの行はつなぐだけ 空白を挟むと、``0.`` と ``5`` のような字句の途中の改行で数が分かれる
    joined = re.sub(r"\\\r?\n", "", text)
    macros = _macros(joined)
    code = _read(joined)
    if code is None or macros.broken or not macros.names.keys().isdisjoint(_VALUE_TYPES):
        return text
    _mark_functions(code)
    loose, kept = _loose_constants(code, macros)
    # 関数の外の初期値と、残す const・配列の長さの中は定数の式 自分の関数を呼ぶ形にできない
    # そこで使うマクロも、たどった先まで直さない
    code.constant = {at for at, number in enumerate(code.functions) if number < 0}
    code.constant.update(at for span in kept for at in span)
    fixed = macros.reached({code.tokens[at].text for at in code.constant if code.is_name(at)})
    taken = f"{joined}\n{around}"
    widths: dict[int, str] = {width: unused_name(f"_spread{width}", taken) for width in (2, 3, 4)}
    used: set[int] = set()
    # return を包む型の関数は、成分の繰り返しを包む呼び出しより外側に来る
    edits = [*_returns(code), *_brace_values(code), *loose, *_repeats(code, macros, widths, used)]
    for token in code.tokens:
        found = _DEFINE.match(token.text) if token.kind == "directive" else None
        if found is None or found.group(1) in fixed:
            continue
        inner = _read(token.text[found.end() :])
        assert inner is not None  # 合わない物があれば上で返している
        shift = token.start + found.end()
        parameters = frozenset(re.findall(r"\w+", found.group(2) or ""))
        edits.extend(
            (start + shift, end + shift, new)
            for start, end, new in _repeats(inner, macros, widths, used, parameters)
        )
    # 同じ所へ足す物は、並びの順（外側が先）のまま置く
    edits.sort(key=lambda edit: edit[0])
    pieces = [_repeat_functions(width, widths[width]) for width in sorted(used)]
    done = 0
    for start, end, new in edits:
        pieces += (joined[done:start], new)
        done = end
    return "".join(pieces) + joined[done:]


type _Edit = tuple[int, int, str]


def _read(text: str) -> _Code | None:
    """字句に分ける 括弧の数が合わなければ ``None``（直さずに GLSL の誤りとして出す）"""
    code = _Code(text)
    waiting: list[int] = []
    for match in _TOKEN.finditer(text):
        token = _Token(match.lastgroup or "", match.group(0), match.start(), match.end())
        at = len(code.tokens)
        code.tokens.append(token)
        if token.text in _CLOSING:
            waiting.append(at)
        elif token.text in (")", "]", "}"):
            if not waiting or _CLOSING[code.tokens[waiting[-1]].text] != token.text:
                return None
            opening = waiting.pop()
            code.pairs[at] = opening
            code.pairs[opening] = at
    return None if waiting else code


def _mark_functions(code: _Code) -> None:
    """関数の本体の字句に番号を付ける 初期値の波かっこ（``= {…}``）は関数の中に数えない"""
    code.functions = [-1] * len(code.tokens)
    at = 0
    number = 0
    while at < len(code.tokens):
        if code.is_mark(at, "{") and code.is_mark(at - 1, ")"):
            for inner in range(at + 1, code.pairs[at]):
                code.functions[inner] = number
            number += 1
        at = code.pairs[at] + 1 if at in code.pairs else at + 1


def _macros(text: str) -> _Macros:
    names: dict[str, frozenset[str]] = {}
    bodies: dict[str, tuple[_Code, frozenset[str]]] = {}
    twice: set[str] = set()
    broken = False
    for line in text.split("\n"):
        match = _DEFINE.match(line)
        if match is None:
            continue
        name = match.group(1)
        body = _read(line[match.end() :])
        if body is None:
            broken = True
            continue
        if name in names:
            twice.add(name)
        found = frozenset(token.text for token in body.tokens if token.kind == "name")
        names[name] = names.get(name, frozenset()) | found
        bodies[name] = body, frozenset(re.findall(r"\w+", match.group(2) or ""))
    # 決め直した物は、使う所でどちらになるかをここでは決められない ほかのマクロを使う物も、
    # 先が何に開くかまでは追わない
    whole = frozenset(
        name
        for name, (body, parameters) in bodies.items()
        if name not in twice
        and _operand(body, len(body.tokens)) == 0
        and not _open_names(body, 0, len(body.tokens)) & (parameters | names.keys())
    )
    return _Macros(names, whole, broken)


def _open_names(code: _Code, start: int, end: int) -> set[str]:
    """``start`` から ``end`` の手前までの、括弧に入っていない名前"""
    found: set[str] = set()
    at = start
    while at < end:
        if code.tokens[at].kind == "name":
            found.add(code.tokens[at].text)
        at = code.pairs[at] + 1 if at in code.pairs else at + 1
    return found


def _operand(code: _Code, end: int) -> int | None:
    """``end`` の字句の手前で終わる式（``a``・``c.a``・``f(x)[0]``・``(a + b)``）の最初の字句"""
    at = end - 1
    while at >= 0:
        token = code.tokens[at]
        if token.kind == "number":
            return at
        if token.kind == "name":
            if token.text in _KEYWORDS:
                return None
            if not code.is_mark(at - 1, "."):
                return at
            at -= 2
        elif token.text == "]":
            at = code.pairs[at] - 1
        elif token.text == ")":
            opening = code.pairs[at]
            before = opening - 1
            if code.is_mark(before, "]"):
                # 配列を作る式（``float[2](…)``）の型の名前まで
                before = code.pairs[before] - 1
            if not code.is_name(before) or code.tokens[before].text in _KEYWORDS:
                return opening
            at = before
        else:
            return None
    return None


def _repeats(
    code: _Code,
    macros: _Macros,
    names: dict[int, str],
    used: set[int],
    parameters: frozenset[str] = frozenset(),
) -> list[_Edit]:
    """成分の繰り返しを、個数ごとの関数（``names``）の呼び出しで包む 使った個数は ``used`` へ足す

    ``parameters`` はマクロの引数の名前 引数には中身の式がそのまま入る
    """
    edits: list[_Edit] = []
    for at in range(1, len(code.tokens) - 1):
        name = code.tokens[at + 1]
        if code.tokens[at].text != "." or _REPEAT.fullmatch(name.text) is None:
            continue
        start = _operand(code, at)
        if start is None or name.text in macros.names:
            continue
        width = len(name.text)
        first = code.tokens[start]
        if first.kind == "number" and start == at - 1:
            wrapper = f"{_number_vector(first.text)}{width}("
        else:
            # 定数の式の中で自分の関数を呼ぶと、定数でなくなる
            if at in code.constant:
                continue
            # まとまっていない引数と置き換えは、包むと掛かる範囲が変わる
            if _open_names(code, start, at) & (parameters | (macros.names.keys() - macros.whole)):
                continue
            used.add(width)
            wrapper = f"{names[width]}("
        if first.start > 0 and re.match(r"\w", code.text[first.start - 1]):
            # ``return(a).xxx`` 間を空けないと前の語とつながる
            wrapper = f" {wrapper}"
        # 後に見つけた物ほど外側 ``a.xxx.xx`` は _spread2(_spread3(a))
        edits.insert(0, (first.start, first.start, wrapper))
        edits.append((code.tokens[at].start, name.end, ")"))
    return edits


def _returns(code: _Code) -> list[_Edit]:
    """``return`` の値を返す型の関数で包む もう同じ型なら、包んでも値は変わらない"""
    edits: list[_Edit] = []
    for at, token in enumerate(code.tokens):
        if token.text != "return" or code.functions[at] < 0 or code.is_mark(at + 1, ";"):
            continue
        kind = _returned_type(code, at)
        end = at + 1
        while end < len(code.tokens) and code.tokens[end].text not in (";", "}"):
            end = code.pairs[end] + 1 if end in code.pairs else end + 1
        if kind is None or not code.is_mark(end, ";"):
            continue
        start = code.tokens[at + 1].start
        # 括弧は 2 重 1 重だと ``return a, b;`` の a が 1 つ目の成分に入る
        # ``return(a)`` は、間を空けないと return とつながる
        gap = " " if token.end == start else ""
        edits.append((start, start, f"{gap}{kind}(("))
        edits.append((code.tokens[end - 1].end, code.tokens[end - 1].end, "))"))
    return edits


def _returned_type(code: _Code, at: int) -> str | None:
    """``at`` の字句が入っている関数の返す型 組み込みの型でなければ ``None``"""
    opening = at
    while code.functions[opening] >= 0:
        opening -= 1
    head = code.pairs[opening - 1]
    if head < 2 or not code.is_name(head - 1) or code.tokens[head - 2].text not in _VALUE_TYPES:
        return None
    return code.tokens[head - 2].text


def _number_vector(number: str) -> str:
    if number[-1] in "uU":
        return "uvec"
    whole = number[:2] in ("0x", "0X") or number.isdigit()
    return "ivec" if whole else "vec"


def _brace_values(code: _Code) -> list[_Edit]:
    """波かっこの初期値を型の関数の形へ 配列の配列は 4.10 に無いので残す"""
    edits: list[_Edit] = []
    for at, token in enumerate(code.tokens):
        if token.text not in _VALUE_TYPES or not code.is_name(at + 1):
            continue
        cursor = at + 1
        while code.is_name(cursor) and code.tokens[cursor].text not in _VALUE_TYPES:
            cursor += 1
            lengths = 0
            while code.is_mark(cursor, "["):
                lengths += 1
                cursor = code.pairs[cursor] + 1
            if code.is_mark(cursor, "="):
                if code.is_mark(cursor + 1, "{") and lengths < 2:
                    edits += _brace_value(code, cursor + 1, token.text, lengths)
                cursor = _expression_end(code, cursor + 1)
            if not code.is_mark(cursor, ","):
                break
            cursor += 1
    return edits


def _brace_value(code: _Code, opening: int, kind: str, lengths: int) -> list[_Edit]:
    closing = code.pairs[opening]
    head, tail = code.tokens[opening], code.tokens[closing]
    edits: list[_Edit] = [(head.start, head.end, f"{kind}{'[]' * lengths}(")]
    cursor = opening + 1
    while cursor < closing:
        if code.is_mark(cursor, "{"):
            edits += _brace_value(code, cursor, kind, 0)
        cursor = _expression_end(code, cursor)
        if code.is_mark(cursor, ",") and cursor + 1 == closing:
            # 終わりの余分な , は波かっこでだけ許される
            edits.append((code.tokens[cursor].start, code.tokens[cursor].end, ""))
        cursor += 1
    return [*edits, (tail.start, tail.end, ")")]


def _expression_end(code: _Code, at: int) -> int:
    """``at`` から始まる式の後ろの字句（``,``・``;``・閉じ括弧）"""
    while at < len(code.tokens) and code.tokens[at].text not in (",", ";", ")", "]", "}"):
        at = code.pairs[at] + 1 if at in code.pairs else at + 1
    return at


def _loose_constants(code: _Code, macros: _Macros) -> tuple[list[_Edit], list[range]]:
    """関数の中の ``const`` を外す 4.10 は定数の式しか置けないが、外せば計算した値も置ける

    配列の長さと ``case`` に使う物は、外すと通らなくなるので残す その初期値をたどった先も残す
    同じ名前が別の関数にもあるので、関数ごとに見る 1 つの宣言に両方が並べば宣言を分ける
    返すのは、外す直しと、残した所の字句の範囲（長さの中も含む）
    """
    edits: list[_Edit] = []
    kept: list[range] = []
    needed, lengths = _length_names(code)
    kept += lengths
    declared: list[tuple[int, list[tuple[str, int, int]]]] = []
    reads: dict[int, list[tuple[str, set[str]]]] = {}
    for at, token in enumerate(code.tokens):
        number = code.functions[at]
        if token.text != "const" or number < 0 or not code.is_name(at + 2):
            continue
        if code.tokens[at + 1].text not in _VALUE_TYPES:
            continue
        names = _declarators(code, at + 2)
        declared.append((at, names))
        reads.setdefault(number, []).extend(
            (name, _read_names(code, range(start + 1, end))) for name, start, end in names
        )
    for number, wanted in needed.items():
        found = macros.reached(wanted)
        while True:
            more = {name for each, uses in reads.get(number, ()) if each in found for name in uses}
            if more <= found:
                break
            found = macros.reached(found | more)
        needed[number] = found
    for at, names in declared:
        keep = [name in needed.get(code.functions[at], ()) for name, _, _ in names]
        kind = code.tokens[at + 1]
        if not keep[0]:
            edits.append((code.tokens[at].start, kind.start, ""))
        for index, (_, start, end) in enumerate(names):
            if keep[index]:
                kept.append(range(start, end))
            if index and keep[index] != keep[index - 1]:
                comma = code.tokens[start - 1]
                qualifier = "const " if keep[index] else ""
                edits.append((comma.start, comma.end, f"; {qualifier}{kind.text} "))
    return edits, kept


def _declarators(code: _Code, at: int) -> list[tuple[str, int, int]]:
    """``at`` から始まる宣言の並びの、名前と、名前から初期値の終わりまでの範囲"""
    found: list[tuple[str, int, int]] = []
    while code.is_name(at):
        end = _expression_end(code, at)
        found.append((code.tokens[at].text, at, end))
        if not code.is_mark(end, ","):
            break
        at = end + 1
    return found


def _length_names(code: _Code) -> tuple[dict[int, set[str]], list[range]]:
    """宣言の長さ（``float w[…]``・``float[…](``）と ``case`` に出てくる名前 関数ごと

    添え字（``w[…]``）は計算した値でよいので数えない
    """
    spans: list[range] = []
    for at, token in enumerate(code.tokens):
        if code.functions[at] < 0:
            continue
        if token.text == "case":
            spans.append(range(at + 1, _label_end(code, at + 1)))
        elif token.text in _VALUE_TYPES:
            spans += _lengths(code, at + 1)
            for _, start, _ in _declarators(code, at + 1) if code.is_name(at + 1) else ():
                spans += _lengths(code, start + 1)
    needed: dict[int, set[str]] = {}
    for span in spans:
        if span:
            names = _read_names(code, span)
            needed.setdefault(code.functions[span.start], set()).update(names)
    return needed, spans


def _label_end(code: _Code, at: int) -> int:
    """``at`` から始まる ``case`` の値の終わりの ``:`` 三項演算子の ``:`` では終わらない

    途中で終わると、後ろの項の const を外してしまい、値が定数の式でなくなって組めない
    """
    waiting = 0
    while at < len(code.tokens):
        if code.is_mark(at, "?"):
            waiting += 1
        elif code.is_mark(at, ":"):
            if not waiting:
                break
            waiting -= 1
        # 括弧の中の三項演算子は中で閉じている
        at = code.pairs[at] + 1 if at in code.pairs else at + 1
    return at


def _read_names(code: _Code, span: range) -> set[str]:
    """``span`` に出てくる名前 成分の読み（``.x``）は除く"""
    return {
        code.tokens[at].text for at in span if code.is_name(at) and not code.is_mark(at - 1, ".")
    }


def _lengths(code: _Code, at: int) -> list[range]:
    """``at`` から並ぶ ``[…]`` の中"""
    found: list[range] = []
    while code.is_mark(at, "["):
        found.append(range(at + 1, code.pairs[at]))
        at = code.pairs[at] + 1
    return found


def _repeat_functions(width: int, name: str) -> str:
    """最初の成分を ``width`` 個並べる関数 スカラーとベクトルの型ごとに重ねる"""
    lines = []
    for scalar, vector in (("float", "vec"), ("int", "ivec"), ("uint", "uvec"), ("bool", "bvec")):
        for size in (1, 2, 3, 4):
            kind = scalar if size == 1 else f"{vector}{size}"
            first = "v" if size == 1 else "v.x"
            lines.append(
                f"{vector}{width} {name}({kind} v) {{ return {vector}{width}({first}); }}\n"
            )
    return "".join(lines)

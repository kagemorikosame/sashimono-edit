"""HLSL から移した本文の、GLSL 4.20 からの書き方を 4.10 の形へ直す（#678）

macOS の OpenGL は 4.1 までで、新しい書き方を許す拡張も無い 台本でよく出る次の書き方を直す

- 同じ成分の繰り返し（``x.xxx``） スカラーに使えるのは 4.20 から 数はそのまま型の関数で包み、
  ほかは型ごとに重ねた関数の呼び出しにして、型を調べずに GLSL に選ばせる
- 波かっこの初期値（``float w[2] = {…}``） 型の関数の形にする
- 計算した値を入れる関数の中の ``const`` ``const`` を外す
- 行の終わりの ``\\`` で続けた行 1 行につなぐ

文字の並びではなく字句に分けて読む 空白・改行はどこにでも置けるので、文字で左の式をたどると
``c .xxxx`` や ``return (a) .xxx`` を読み違え、拡張のある機械で描けていた台本まで描けなくなる
（#680 の審査） **読み取れない所は断らずにそのまま残す** 拡張のある機械では今までどおり通り、
無い機械では GLSL の誤りとして互換性レポートに残る
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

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
    """字句の並び 括弧の相手と、波かっこの深さを添える"""

    text: str
    tokens: list[_Token] = field(default_factory=list)
    pairs: dict[int, int] = field(default_factory=dict)
    depths: list[int] = field(default_factory=list)

    def is_mark(self, at: int, mark: str) -> bool:
        return 0 <= at < len(self.tokens) and self.tokens[at].text == mark

    def is_name(self, at: int) -> bool:
        return 0 <= at < len(self.tokens) and self.tokens[at].kind == "name"


@dataclass(frozen=True, slots=True)
class _Macro:
    parameters: frozenset[str]
    #: 中身が 1 つの式としてまとまっているか ``a + b`` のような中身の後ろの ``.xxx`` は b にだけ
    #: 掛かるので、呼び出しで包むと値が変わる
    whole: bool


def plain_glsl(text: str) -> tuple[str, str]:
    """返すのは、足す関数の宣言と、直した本文"""
    text = re.sub(r"\\\r?\n", " ", text)
    # 置き換えの中身は、マクロの行ごとに別に読む 行の外の括弧や文とは続いていない
    macros = _macros(text)
    code = _read(text)
    if code is None:
        return "", text
    widths: set[int] = set()
    outside = {
        token.text
        for token, depth in zip(code.tokens, code.depths, strict=True)
        if depth == 0 and token.kind == "name"
    }
    loose, kept = _loose_constants(code)
    for span in kept:
        # 残す const の中で関数を呼ぶと、定数でなくなって配列の長さに使えない
        # 関数の外と同じ扱いにする
        for at in span:
            code.depths[at] = 0
    edits = [*_brace_values(code), *loose, *_repeats(code, macros, widths)]
    for token in code.tokens:
        found = _DEFINE.match(token.text) if token.kind == "directive" else None
        # 関数の外の初期値で使うマクロは、関数を呼ぶ形にすると定数でなくなる
        if found is None or found.group(1) in outside:
            continue
        inner = _read(token.text[found.end() :])
        if inner is None:
            continue
        inner.depths = [1] * len(inner.tokens)
        shift = token.start + found.end()
        fixed = macros[found.group(1)].parameters
        edits.extend(
            (start + shift, end + shift, new)
            for start, end, new in _repeats(inner, macros, widths, fixed)
        )
    # 同じ所へ足す物は、並びの順（外側が先）のまま置く
    edits.sort(key=lambda edit: edit[0])
    pieces: list[str] = []
    done = 0
    for start, end, new in edits:
        pieces += (text[done:start], new)
        done = end
    functions = "".join(_repeat_functions(width) for width in sorted(widths))
    return functions, "".join(pieces) + text[done:]


type _Edit = tuple[int, int, str]


def _read(text: str) -> _Code | None:
    """字句に分ける 括弧の数が合わなければ ``None``（直さずに GLSL の誤りとして出す）"""
    code = _Code(text)
    waiting: list[int] = []
    depth = 0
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
            depth -= token.text == "}"
        code.depths.append(depth)
        depth += token.text == "{"
    return None if waiting else code


def _macros(text: str) -> dict[str, _Macro]:
    found: dict[str, _Macro] = {}
    for line in text.split("\n"):
        match = _DEFINE.match(line)
        if match is None:
            continue
        body = _read(line[match.end() :])
        whole = body is not None and _operand(body, len(body.tokens)) == 0
        parameters = frozenset(re.findall(r"\w+", match.group(2) or ""))
        found[match.group(1)] = _Macro(parameters, whole)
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
    macros: dict[str, _Macro],
    widths: set[int],
    fixed: frozenset[str] = frozenset(),
) -> list[_Edit]:
    """成分の繰り返しを呼び出しで包む ``fixed`` はマクロの引数の名前"""
    edits: list[_Edit] = []
    for at in range(1, len(code.tokens) - 1):
        name = code.tokens[at + 1]
        if code.tokens[at].text != "." or _REPEAT.fullmatch(name.text) is None:
            continue
        start = _operand(code, at)
        if start is None:
            continue
        width = len(name.text)
        first = code.tokens[start]
        if first.kind == "number" and start == at - 1:
            wrapper = f"{_number_vector(first.text)}{width}("
        else:
            # 関数の外の初期値は、関数を呼ぶと定数でなくなる
            if code.depths[at] == 0:
                continue
            # 引数と置き換えは中身の式がそのまま入る まとまっていないと、包む範囲が変わる
            macro = macros.get(first.text)
            if first.text in fixed or (macro is not None and not macro.whole):
                continue
            widths.add(width)
            wrapper = f"_spread{width}("
        if first.start > 0 and re.match(r"\w", code.text[first.start - 1]):
            # ``return(a).xxx`` 間を空けないと前の語とつながる
            wrapper = f" {wrapper}"
        # 後に見つけた物ほど外側 ``a.xxx.xx`` は _spread2(_spread3(a))
        edits.insert(0, (first.start, first.start, wrapper))
        edits.append((code.tokens[at].start, name.end, ")"))
    return edits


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


@dataclass(frozen=True, slots=True)
class _Constant:
    """関数の中の ``const`` の宣言 1 つ"""

    at: int
    end: int
    names: frozenset[str]
    #: 初期値に出てくる名前（成分の読みと、呼ぶ関数は除く）
    reads: frozenset[str]
    #: 初期値で呼ぶ関数
    calls: frozenset[str]


def _loose_constants(code: _Code) -> tuple[list[_Edit], list[range]]:
    """計算した値を入れる ``const`` を外す 4.10 は定数の式しか置けない

    配列の長さと ``case`` に使う物は、外すと通らなくなる その元をたどった先の ``const`` も含めて残す
    ただし初期値が定数の式でなければ、もともとそこには使えない（添え字に使っているだけ）ので外す
    返すのは、外す直しと、残した宣言の字句の範囲
    """
    constants: list[_Constant] = []
    known: set[str] = set()
    for at, token in enumerate(code.tokens):
        if token.text != "const" or not code.is_name(at + 1):
            continue
        if code.tokens[at + 1].text not in _VALUE_TYPES:
            continue
        constant = _constant(code, at)
        known |= constant.names
        if code.depths[at] > 0:
            constants.append(constant)
    ours = {
        code.tokens[at - 1].text
        for at, token in enumerate(code.tokens)
        if token.text == "(" and code.is_name(at - 1) and code.is_mark(code.pairs[at] + 1, "{")
    } | {"_fetch", "_sample"}
    needed = _length_names(code)
    while True:
        more = {name for each in constants if each.names & needed for name in each.reads}
        if more <= needed:
            break
        needed |= more
    # 定数でない物を読む const は定数でない 先に外れた物を読む物へも順に広げる
    while True:
        moving = [each for each in constants if not each.reads <= known or each.calls & ours]
        lost = {name for each in moving for name in each.names} & known
        if not lost:
            break
        known -= lost
    dropped = [each for each in constants if each in moving or not each.names & needed]
    kept = [range(each.at, each.end) for each in constants if each not in dropped]
    return [
        (code.tokens[each.at].start, code.tokens[each.at + 1].start, "") for each in dropped
    ], kept


def _constant(code: _Code, at: int) -> _Constant:
    names: set[str] = set()
    reads: set[str] = set()
    calls: set[str] = set()
    cursor = end = at + 2
    while code.is_name(cursor):
        names.add(code.tokens[cursor].text)
        end = _expression_end(code, cursor)
        for inner in range(cursor + 1, end):
            if not code.is_name(inner) or code.is_mark(inner - 1, "."):
                continue
            text = code.tokens[inner].text
            if code.is_mark(inner + 1, "("):
                calls.add(text)
            elif text not in _VALUE_TYPES and text not in ("true", "false"):
                reads.add(text)
        if not code.is_mark(end, ","):
            break
        cursor = end + 1
    return _Constant(at, end, frozenset(names), frozenset(reads), frozenset(calls))


def _length_names(code: _Code) -> set[str]:
    """``[…]`` と ``case`` の中に出てくる名前"""
    found: set[str] = set()
    for at, token in enumerate(code.tokens):
        if token.text == "[":
            end = code.pairs[at]
        elif token.text == "case":
            end = at + 1
            while end < len(code.tokens) and code.tokens[end].text != ":":
                end += 1
        else:
            continue
        found |= {each.text for each in code.tokens[at + 1 : end] if each.kind == "name"}
    return found


def _repeat_functions(width: int) -> str:
    """最初の成分を ``width`` 個並べる関数 スカラーとベクトルの型ごとに重ねる"""
    lines = []
    for scalar, vector in (("float", "vec"), ("int", "ivec"), ("uint", "uvec"), ("bool", "bvec")):
        for size in (1, 2, 3, 4):
            kind = scalar if size == 1 else f"{vector}{size}"
            first = "v" if size == 1 else "v.x"
            lines.append(
                f"{vector}{width} _spread{width}({kind} v) {{ return {vector}{width}({first}); }}\n"
            )
    return "".join(lines)
